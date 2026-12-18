"""Charge running intervals once per autonomous root, including superseded attempts."""

import json
from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import AgentTask, ExecutionAttempt

ROOT_SECONDS = 1800
ATTEMPT_SECONDS = 900


def intervals(attempt: ExecutionAttempt, now: datetime) -> list[tuple[str, float, float]]:
    records = list(attempt.intent.get("intervals", []))
    if attempt.status in {"queued", "waiting", "running"}:
        start = attempt.intent.get("since", attempt.created_at.timestamp())
        end = min(now, attempt.deadline).timestamp()
        if end > start:
            records.append((attempt.status, start, end))
    return records


def close(attempt: ExecutionAttempt, now: datetime) -> None:
    if attempt.intent.get("autonomous"):
        attempt.intent = {
            **attempt.intent,
            "intervals": intervals(attempt, now),
            "since": now.timestamp(),
        }


def elapsed(records: list[tuple[str, float, float]], state: str) -> float:
    end = total = 0.0
    for kind, left, right in sorted(records, key=lambda row: row[1]):
        if kind == state:
            total += max(0, right - max(end, left))
            end = max(end, right)
    return total


async def remaining(db: AsyncSession, attempt: ExecutionAttempt, now: datetime) -> float:
    if not attempt.task_id:
        return 0
    task = await db.get(AgentTask, attempt.task_id)
    if not task:
        return 0
    history = await db.scalars(
        select(ExecutionAttempt)
        .join(AgentTask, col(ExecutionAttempt.task_id) == AgentTask.id)
        .where(
            AgentTask.org_id == attempt.org_id,
            AgentTask.workspace_id == attempt.workspace_id,
            AgentTask.conversation_id == attempt.conversation_id,
            AgentTask.root_task_id == task.root_task_id,
        )
    )
    records = [row for item in history for row in intervals(item, now)]
    return max(0, ROOT_SECONDS - elapsed(records, "running"))


async def begin(db: AsyncSession, attempt: ExecutionAttempt, now: datetime) -> bool:
    if not attempt.intent.get("autonomous"):
        return True
    budget = await remaining(db, attempt, now)
    close(attempt, now)
    own = ATTEMPT_SECONDS - elapsed(intervals(attempt, now), "running")
    attempt.deadline = now + timedelta(seconds=min(budget, own))
    return attempt.deadline > now


async def requeue(db: AsyncSession, attempt: ExecutionAttempt, now: datetime) -> bool:
    if attempt.intent.get("autonomous"):
        if await remaining(db, attempt, now) <= 0:
            return False
        close(attempt, now)
        attempt.deadline = now + timedelta(seconds=ATTEMPT_SECONDS)
    attempt.status = "queued"
    return True


def project(attempt: ExecutionAttempt, now: datetime, budget: float) -> dict[str, Any]:
    if not attempt.intent.get("autonomous"):
        return {}
    live = attempt.status in {"queued", "running", "waiting"}
    reason = attempt.intent.get("pause_reason")
    if not live and "intervals" not in attempt.intent:
        return {"pause_reason": reason, "timing": None}
    records = intervals(attempt, now)
    return {
        "pause_reason": reason,
        "timing_live_seconds": max(0, ceil((attempt.deadline - now).total_seconds()))
        if live and not reason
        else 0,
        "timing": {
            "queue": int(elapsed(records, "queued")),
            "execution": int(elapsed(records, "running")),
            "waiting": int(elapsed(records, "waiting")),
            "remaining": ceil(budget),
        },
    }


def allow_decision(attempt: ExecutionAttempt) -> bool:
    # Reserve one decision. Only a committed step or novel delivered evidence refunds it.
    count = attempt.intent.get("idle_decisions", 0)
    if count >= 3:
        attempt.intent = {**attempt.intent, "pause_reason": "no_progress"}
        return False
    attempt.intent = {**attempt.intent, "idle_decisions": count + 1}
    return True


def record_evidence(owner: ExecutionAttempt, envelope: dict[str, Any]) -> None:
    payload = [envelope.get("data"), envelope.get("artifacts")]
    digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    seen = owner.intent.get("seen_evidence", [])
    if digest not in seen:
        owner.intent = {
            **owner.intent,
            "idle_decisions": 0,
            "seen_evidence": [*seen, digest],
        }
