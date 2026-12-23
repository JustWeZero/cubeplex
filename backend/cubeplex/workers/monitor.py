"""Read-only operator snapshot. No task payloads or credential-bearing URLs."""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def queue_metrics(db: AsyncSession, now: datetime) -> dict[str, dict[str, int | float]]:
    """Count each attempt once, even when it has multiple delivery generations."""
    result = await db.execute(
        text("""
            WITH attempts AS (
              SELECT a.queue, a.status, a.lease_until,
                bool_or(op.state = 'unknown') AS uncertain,
                count(*) FILTER (WHERE d.status = 'pending') AS pending,
                count(*) FILTER (WHERE d.status IN ('sending','sent')) AS in_transit,
                count(*) FILTER (WHERE d.status IN ('sending','sent')
                                  AND d.available_at <= :now) AS overdue,
                count(*) FILTER (WHERE d.status = 'expired') AS expired
              FROM execution_attempts a
              LEFT JOIN execution_dispatches d ON d.attempt_id = a.id
              LEFT JOIN external_operations op ON op.attempt_id = a.id
              GROUP BY a.id
            )
            SELECT queue,
              count(*) FILTER (WHERE status = 'queued') AS queued,
              count(*) FILTER (WHERE status = 'running') AS active,
              count(*) FILTER (WHERE status IN ('blocked','waiting','preparing')) AS waiting,
              count(*) FILTER (WHERE status = 'reconciling') AS reconciling,
              count(*) FILTER (WHERE status = 'running' AND lease_until <= :now)
                AS expired_leases,
              count(*) FILTER (WHERE uncertain AND status <> 'running') AS external_unknown,
              sum(pending)::bigint AS pending,
              sum(in_transit)::bigint AS in_transit,
              sum(overdue)::bigint AS overdue,
              sum(expired)::bigint AS expired_deliveries,
              count(*) FILTER (WHERE status = 'failed')::float /
                nullif(count(*) FILTER (WHERE status IN ('failed','completed')), 0)
                AS failure_rate
            FROM attempts GROUP BY queue
        """),
        {"now": now},
    )
    return {
        row["queue"]: {k: v for k, v in row.items() if k != "queue" and v is not None}
        for row in result.mappings()
    }


async def job_inventory(db: AsyncSession, now: datetime) -> list[dict[str, object]]:
    """Read-only drain report. Never select credentials, descriptors or remote payloads."""
    rows = await db.execute(
        text("""
            SELECT j.workspace_id, j.id AS job_id, j.attempt_id, j.state, j.revision,
                   a.status AS attempt_status, a.queue, a.resume_pending,
                   j.next_check_at, j.deadline_at, e.delivery_state, e.created_at AS event_at,
                   j.state = 'tracking' AND COALESCE(j.lease_until <= :now, false)
                       AS monitor_expired,
                   a.status = 'running' AND COALESCE(a.lease_until <= :now, false)
                       AS worker_expired,
                   j.state = 'needs_review' OR a.status = 'reconciling'
                     OR (j.state = 'submitting' AND (
                         a.status <> 'running' OR COALESCE(a.lease_until <= :now, true)
                     ))
                     AS manual_review
            FROM tool_jobs j
            JOIN execution_attempts a ON a.id = j.attempt_id
            LEFT JOIN tool_job_events e ON e.job_id = j.id AND e.revision = j.revision
            WHERE j.state IN ('prepared', 'submitting', 'tracking', 'needs_review')
               OR e.delivery_state = 'pending'
               OR a.status NOT IN ('completed', 'failed', 'cancelled')
            ORDER BY j.created_at, j.id
        """),
        {"now": now},
    )
    return [dict(row) for row in rows.mappings()]


async def main() -> int:
    from cubeplex.db.engine import async_session_maker, engine

    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", action="store_true", help="List outstanding external tool jobs")
    args = parser.parse_args()
    try:
        async with async_session_maker() as db:
            if args.jobs:
                print(json.dumps(await job_inventory(db, datetime.now(UTC)), default=str))
                return 0
            queues = await queue_metrics(db, datetime.now(UTC))
        from cubeplex.workers.celery_app import app

        workers = app.control.inspect(timeout=3).active_queues() or {}
        pools = {name: [q["name"] for q in entries] for name, entries in workers.items()}
        print(json.dumps({"workers": pools, "queues": queues}))
        served = {q for names in pools.values() for q in names}
        unhealthy = any(
            m["overdue"]
            or m["expired_leases"]
            or m["reconciling"]
            or m["external_unknown"]
            or (m["queued"] and queue not in served)
            for queue, m in queues.items()
        )
        return int(not pools or unhealthy)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    raise SystemExit(asyncio.run(main(), loop_factory=factory))
