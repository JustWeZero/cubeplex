"""Claim due observations in short transactions, independent of Worker leases."""

import asyncio
import json
import math
import random
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx
from loguru import logger
from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from cubeplex.config import config
from cubeplex.credentials.encryption import EncryptionBackend, FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.models import ConversationExecutionAdmission, ExecutionAttempt, ToolJob
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.repositories.tool_job import ToolJobRepository, job_changed, settle_job
from cubeplex.services.conversation_execution import (
    ConversationExecutionService,
    ExecutionRevokedError,
)
from cubeplex.services.tool_job_access import Catalog, bound_catalog, call_once, callback_connector
from cubeplex.services.tool_job_protocol import (
    Data,
    Operation,
    StartToolJob,
    mcp_data,
    resolve_args,
)
from cubeplex.services.tool_job_results import download, download_args, expiring
from cubeplex.services.worker_control import DISPATCH_WAKE, notify_worker


def retry_after(value: str | None, now: datetime) -> float:
    if not value:
        return 0
    try:
        if value.isdigit():
            return min(int(value), 7 * 86400)
        return max(0, (parsedate_to_datetime(value) - now).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0


def delay(epoch: int, failures: int, minimum: float) -> float:
    seconds = (2, 5, 10, 20, 30)[min(epoch, 4)]
    if failures:
        seconds = 300 if failures >= 5 else 5 * 2 ** (failures - 1)
    return max(minimum, min(300, seconds + random.uniform(0, seconds / 10)))


async def claim(
    now: datetime, *, job_id: str | None = None, redis: Redis | None = None
) -> ToolJob | None:
    due = select(ToolJob).where(
        col(ToolJob.state) == "tracking",
        or_(col(ToolJob.next_check_at) <= now, col(ToolJob.deadline_at) <= now),
        or_(col(ToolJob.lease_until).is_(None), col(ToolJob.lease_until) <= now),
    )
    if job_id:
        due = due.filter_by(id=job_id)
    elif redis is not None:
        # One turn per due workspace, regardless of its backlog. The shared cursor
        # is only a scheduling hint. A reset cannot lose or duplicate a claim.
        ws = col(ToolJob.workspace_id)
        async with async_session_maker() as db:
            workspaces = (await db.scalars(due.with_only_columns(ws).distinct().order_by(ws))).all()
        if not workspaces:
            return None
        turn = await redis.incr(f"{config.redis.key_prefix}:tool-job:turn")
        due = due.where(ws == workspaces[(turn - 1) % len(workspaces)])
    async with async_session_maker.begin() as db:
        row = await db.scalar(
            due.order_by(col(ToolJob.next_check_at), col(ToolJob.id))
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if row:
            row.monitor_epoch += 1
            row.lease_until = now + timedelta(seconds=60)
        return row


async def authorized_query(
    db: AsyncSession, row: ToolJob, backend: EncryptionBackend
) -> tuple[StartToolJob, Catalog]:
    service = ConversationExecutionService(db, org_id=row.org_id, workspace_id=row.workspace_id)
    admission = await service.lock_live_admission(row.admission_id)
    attempt = await db.get(ExecutionAttempt, row.attempt_id, with_for_update=True)
    if (
        not attempt
        or attempt.status not in {"running", "waiting", "queued"}
        or admission.actor_user_id != row.actor_user_id
        or not await db.scalar(
            ToolJobRepository(db, attempt, row.actor_user_id).family.filter_by(
                id=row.id, state=row.state, revision=row.revision, monitor_epoch=row.monitor_epoch
            )
        )
    ):
        raise PermissionError("Caller is no longer active")
    return await bound_catalog(db, attempt, row, backend)


async def record(
    claimed: ToolJob,
    state: str,
    observed: bytes | None,
    now: datetime,
    *,
    minimum: float = 0,
    failed: bool = False,
    suppressed: bool = False,
    downloaded: bool = False,
) -> bool:
    async with async_session_maker.begin() as db:
        service = ConversationExecutionService(
            db, org_id=claimed.org_id, workspace_id=claimed.workspace_id
        )
        try:
            admission = await service.lock_live_admission(claimed.admission_id)
        except (LookupError, ExecutionRevokedError):
            admission = None
            suppressed = True
        attempt = await db.get(ExecutionAttempt, claimed.attempt_id, with_for_update=True)
        row = await db.scalar(
            select(ToolJob)
            .filter_by(
                org_id=claimed.org_id,
                workspace_id=claimed.workspace_id,
                id=claimed.id,
                state=claimed.state,
                monitor_epoch=claimed.monitor_epoch,
                revision=claimed.revision,
            )
            .with_for_update()
        )
        if not row or not attempt or not row.lease_until or row.lease_until <= now:
            return False
        if admission and (
            admission.run_finished_at
            or admission.actor_user_id != row.actor_user_id
            or attempt.status not in {"running", "waiting", "queued"}
        ):
            admission = None
            suppressed = True
        if admission:
            try:
                if suppressed:
                    raise PermissionError
                backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
                await bound_catalog(db, attempt, row, backend)
            except (PermissionError, ValueError, LookupError):
                await service.stop_unauthorized_worker(admission, now)
                return False
        if suppressed:
            state, observed, downloaded = "needs_review", None, False

        if row.state == "tracking" and row.deadline_at <= now and not suppressed:
            state, observed, downloaded = "expired", None, False
        row.updated_at = now
        row.lease_until = None
        row.failure_count = row.failure_count + 1 if failed else 0
        if downloaded and state == "ready" and row.state == "ready":
            row.observation_ciphertext = observed
            row.result_ref = f"download:{row.revision}"
            return False
        if state == "tracking":
            # Save the terminal response while retrying a download. Never poll status again.
            if observed:
                row.observation_ciphertext = observed
            row.state = state
            seconds = delay(row.monitor_epoch, row.failure_count, minimum)
            row.next_check_at = min(row.deadline_at, now + timedelta(seconds=seconds))
            return False
        await complete_observation(
            db,
            row,
            attempt,
            admission,
            state,
            observed,
            now,
            suppressed=suppressed,
            downloaded=downloaded,
        )
        return not suppressed


async def complete_observation(
    db: AsyncSession,
    row: ToolJob,
    attempt: ExecutionAttempt,
    admission: ConversationExecutionAdmission | None,
    state: str,
    observed: bytes | None,
    now: datetime,
    *,
    suppressed: bool = False,
    downloaded: bool = False,
) -> None:
    """Both sources lock admission, attempt and the tracking revision before settling."""
    settle_job(db, row, state, now, suppressed=suppressed)
    if state == "cancelled":
        row.remote_cancel = "confirmed"
    row.observation_ciphertext = observed
    if downloaded:
        row.result_ref = f"download:{row.revision}"
    if admission:
        repo = ExecutionAttemptRepository(db, clock=lambda: now)
        if not await repo.wake_jobs(attempt, admission):
            await job_changed(db, row, attempt)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class _Busy(Exception):
    pass


@asynccontextmanager
async def _slot(redis: Redis, connector: str) -> AsyncIterator[None]:
    # A rate window can expire while the request is still in flight. Keep a
    # separate, token-owned lock with a TTL longer than the request timeout.
    lock = redis.lock(f"{config.redis.key_prefix}:tool-job:active:{connector}", timeout=60)
    if not await lock.acquire(blocking=False):
        raise _Busy
    try:
        async with asyncio.timeout(40):
            yield
    finally:
        await lock.release()


async def limited_download(
    catalog: Catalog,
    op: Operation,
    params: Data,
    actor: str,
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
) -> bytes:
    connector = catalog.tools[op.tool]["connector_id"]
    key = f"{config.redis.key_prefix}:tool-job:limit:{connector}"
    # A status check on this same connection may just have finished.
    remaining = await redis.pttl(key)
    if 0 < remaining <= 1000:
        await asyncio.sleep(remaining / 1000)
    async with _slot(redis, connector):
        if not await redis.set(key, "download", ex=1, nx=True):
            raise _Busy
        try:
            return await download(catalog, op, params, actor, backend, http, redis)
        except Exception as exc:
            while isinstance(exc, ExceptionGroup):
                exc = exc.exceptions[0]
            if isinstance(exc, httpx.HTTPStatusError):
                minimum = retry_after(exc.response.headers.get("Retry-After"), _utcnow())
                if minimum:
                    await redis.set(key, "download", ex=math.ceil(minimum))
            raise


async def observe_one(
    backend: EncryptionBackend,
    http: httpx.AsyncClient,
    redis: Redis,
    *,
    job_id: str | None = None,
    clock: Callable[[], datetime] = _utcnow,
) -> bool:
    row = await claim(clock(), job_id=job_id, redis=redis)
    if not row:
        return False
    key = None
    observed = None
    minimum = 0.0
    failed = suppressed = downloaded = False
    try:
        try:
            async with async_session_maker.begin() as db:
                job, catalog = await authorized_query(db, row, backend)
        except (LookupError, PermissionError, ValueError):
            suppressed = True
            raise
        if not row.receipt_ciphertext:
            raise ValueError("Missing receipt")
        receipt = json.loads(await backend.decrypt(row.receipt_ciphertext))
        args = resolve_args(job.observe.args, receipt)
        name = job.observe.tool
        connector = catalog.tools[name]["connector_id"]
        key = f"{config.redis.key_prefix}:tool-job:limit:{connector}"
        if row.deadline_at <= clock():
            state = "expired"
        elif row.observation_ciphertext and isinstance(job.result, Operation):
            data = json.loads(await backend.decrypt(row.observation_ciphertext))
            state = "ready"
        elif not await redis.set(key, row.id, ex=1, nx=True):
            state = "tracking"
            minimum = max(1, await redis.ttl(key))
        else:
            async with _slot(redis, connector):
                raw = await call_once(catalog, name, args, row.actor_user_id, backend, http, redis)
            data = mcp_data(raw, catalog.schemas[name].get("output_schema"))
            state = job.classify(data)
            if state in {"ready", "failed"}:
                observed = await backend.encrypt(json.dumps(data).encode())
            if state == "tracking" and callback_connector(job, catalog):
                minimum = 300
            interval = data.get("retry_after")
            if (
                isinstance(interval, (float, int))
                and not isinstance(interval, bool)
                and 0 < interval <= 604800
            ):
                minimum = max(minimum, interval)
                await redis.set(key, row.id, ex=math.ceil(interval))
        if state == "ready" and isinstance(job.result, Operation):
            params = download_args(catalog, job.result, receipt, data)
            if row.observation_ciphertext or expiring(data) or expiring(receipt):
                async with async_session_maker.begin() as db:
                    _, catalog = await authorized_query(db, row, backend)
                key = None  # limited_download applies Retry-After to its own connector.
                observed = await limited_download(
                    catalog, job.result, params, row.actor_user_id, backend, http, redis
                )
                downloaded = True
    except _Busy:
        state = "tracking"
        minimum = 1
    except (ValueError, LookupError, PermissionError):
        state = "needs_review"
    except Exception as exc:
        state = "tracking"
        failed = True
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        if isinstance(exc, httpx.HTTPStatusError):
            minimum = retry_after(exc.response.headers.get("Retry-After"), clock())
            if minimum and key:
                await redis.set(key, row.id, ex=math.ceil(minimum))
            if 400 <= exc.response.status_code < 500 and exc.response.status_code not in (408, 429):
                state = "needs_review"
    if await record(
        row,
        state,
        observed,
        clock(),
        minimum=minimum,
        failed=failed,
        suppressed=suppressed,
        downloaded=downloaded,
    ):
        await asyncio.gather(notify_worker(row.run_id), notify_worker(DISPATCH_WAKE))
    return True


_POLLERS = 4


async def _poll(
    index: int, http: httpx.AsyncClient, redis: Redis, clock: Callable[[], datetime]
) -> None:
    # Spread each dispatcher's first sweep across a second after restart.
    offset = (index + random.random()) / _POLLERS
    logger.debug("Tool job monitor slot={} startup_delay_ms={}", index, int(offset * 1000))
    await asyncio.sleep(offset)
    while True:
        try:
            # Disabling submissions must not strand accepted work.
            backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
            if await observe_one(backend, http, redis, clock=clock):
                continue
        except Exception:
            logger.warning("Tool job monitoring unavailable")
        await asyncio.sleep(1)


async def monitor(*, clock: Callable[[], datetime] = _utcnow) -> None:
    async with httpx.AsyncClient(timeout=30) as http, Redis.from_url(config.redis.url) as redis:
        async with asyncio.TaskGroup() as group:
            for index in range(_POLLERS):
                group.create_task(_poll(index, http, redis, clock))
