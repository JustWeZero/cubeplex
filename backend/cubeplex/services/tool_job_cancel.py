"""Stop local tracking and separately account for one authorized provider request."""

import json
from datetime import UTC, datetime

import httpx
from cubeloop.hitl import CheckpointedChannel
from redis.asyncio import Redis

from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.db.engine import async_session_maker
from cubeplex.models import ExecutionAttempt, ToolJobEvent
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.repositories.tool_job import ToolJobRepository
from cubeplex.services.conversation_execution import ConversationExecutionService
from cubeplex.services.tool_job_access import bound_catalog, call_once
from cubeplex.services.tool_job_protocol import Data, mcp_data, resolve_args, validate_data
from cubeplex.services.worker_control import DISPATCH_WAKE, notify_worker
from cubeplex.services.write_approval import consent_policy, question


async def cancel_job(
    attempt: ExecutionAttempt,
    actor: str,
    job_id: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
    *,
    lease: ExecutionLease | None = None,
    channel: CheckpointedChannel | None = None,
    approval: str | None = None,
    local_only: bool = False,
) -> Data:
    async with async_session_maker.begin() as db:
        service = ConversationExecutionService(
            db, org_id=attempt.org_id, workspace_id=attempt.workspace_id
        )
        admission = await service.lock_live_admission(attempt.admission_id)
        repo = ExecutionAttemptRepository(db)
        current = (
            await repo.lock_owned(lease, check_jobs=True)
            if lease
            else await db.get(ExecutionAttempt, attempt.id, with_for_update=True)
        )
        if (
            not current
            or current.id != attempt.id
            or current.admission_id != admission.id
            or actor != admission.actor_user_id
            or current.task_id != attempt.task_id
        ):
            raise PermissionError
        owner = ToolJobRepository(db, current, actor).owner.filter_by(id=job_id)
        row = await db.scalar(owner.with_for_update())
        if not row:
            raise LookupError
        job, catalog = await bound_catalog(db, current, row, backend)
        result: Data = {"job_id": row.id, "state": row.state, "remote_cancel": row.remote_cancel}
        if row.state != "tracking":
            return result
        if current.status not in {"queued", "running", "waiting"} or admission.run_finished_at:
            raise PermissionError
        if not lease and not await repo.jobs_permitted(current, admission):
            await db.commit()
            raise PermissionError
        op = None if local_only else job.cancel
        if op:
            if not row.receipt_ciphertext:
                raise PermissionError
            receipt = json.loads(await backend.decrypt(row.receipt_ciphertext))
            args = resolve_args(op.args, receipt)
            validate_data(args, catalog.schemas[op.tool].get("input_schema"))
            action = f"{current.agent_id}/{op.tool}"
            key, writes = await consent_policy(
                db, current, actor, action, [row.id, row.revision, catalog.tools[op.tool], args]
            )
            if not writes:
                raise PermissionError
            if key and key != approval:
                if approval:
                    raise PermissionError("Action changed")
                prompt = question(key, action, {"job_id": row.id, "arguments": op.args})
                if not lease:
                    return {
                        **result,
                        "remote_cancel": "approval_required",
                        "approval": {"key": key, "prompt": prompt.prompt},
                    }
                if not channel:
                    raise PermissionError
                await db.commit()
                if await channel.ask([prompt]) != {key: "approve"}:
                    raise PermissionError
                return await cancel_job(
                    attempt, actor, job_id, backend, http, redis, lease=lease, approval=key
                )

        # Commit the single-use write claim before network I/O, including on lost replies.
        row.remote_cancel = (
            "unconfirmed" if op else "not_requested" if local_only else "unsupported"
        )
        row.state = "cancelled"
        row.revision += 1
        row.next_check_at = row.lease_until = None
        row.updated_at = datetime.now(UTC)
        db.add(
            ToolJobEvent(
                org_id=row.org_id,
                workspace_id=row.workspace_id,
                attempt_id=row.attempt_id,
                job_id=row.id,
                revision=row.revision,
                state=row.state,
            )
        )
        await repo.wake_jobs(current, admission)
        result.update(state=row.state, remote_cancel=row.remote_cancel)
    if op:
        try:
            raw = await call_once(catalog, op.tool, args, actor, backend, http, redis)
            data = mcp_data(raw, catalog.schemas[op.tool].get("output_schema"))
            remote = "confirmed" if job.classify(data) == "cancelled" else "requested"
        except Exception:
            remote = "unconfirmed"
        async with async_session_maker.begin() as db:
            saved = await db.scalar(owner.filter_by(revision=row.revision).with_for_update())
            if saved:
                saved.remote_cancel = remote
                saved.updated_at = datetime.now(UTC)
        result.update(remote_cancel=remote)
    await notify_worker(row.run_id)
    await notify_worker(DISPATCH_WAKE)
    return result
