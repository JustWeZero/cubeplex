"""Connector-signed job events. Only deployment settings can confer authority."""

import asyncio
import hmac
import json
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.models import ExecutionAttempt, ToolJob
from cubeplex.repositories.tool_job import ToolJobRepository
from cubeplex.services.conversation_execution import ConversationExecutionService
from cubeplex.services.tool_job_access import bound_catalog, callback_connector, callback_policy
from cubeplex.services.tool_job_monitor import complete_observation
from cubeplex.services.tool_job_protocol import Data, Operation, Strict, pointer, validate_data
from cubeplex.services.tool_job_results import download_args, expiring
from cubeplex.services.worker_control import DISPATCH_WAKE, notify_worker

router = APIRouter()


class Callback(Strict):
    connector_id: str = Field(min_length=1, max_length=20)
    job_id: str = Field(min_length=1, max_length=20)
    event_id: int = Field(gt=0, le=2**63 - 1)
    timestamp: int
    remote_id: str | int
    observation: Data | None = None


async def _apply(event: Callback, signature: str, authoritative: bool) -> str | Response | None:
    backend = FernetBackend(parse_vault_keys(config.get("auth.vault_key")))
    async with async_session_maker.begin() as db:
        seed = await db.get(ToolJob, event.job_id)
        if not seed:
            raise PermissionError
        service = ConversationExecutionService(
            db, org_id=seed.org_id, workspace_id=seed.workspace_id
        )
        admission = await service.lock_live_admission(seed.admission_id)
        attempt = await db.get(ExecutionAttempt, seed.attempt_id, with_for_update=True)
        if not attempt or admission.actor_user_id != seed.actor_user_id:
            raise PermissionError
        owner = ToolJobRepository(db, attempt, seed.actor_user_id).family
        row: ToolJob | None = await db.scalar(
            owner.filter_by(id=event.job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        now = datetime.now(UTC)
        if not row or abs(now.timestamp() - event.timestamp) > 300:
            raise PermissionError
        binding = json.loads(await backend.decrypt(row.binding_ciphertext))
        previous = binding.get("last_callback")
        if previous and event.event_id <= previous[0]:
            if previous == [event.event_id, signature]:
                return None
            raise PermissionError
        if (
            row.state not in {"submitting", "tracking"}
            or row.deadline_at <= now
            or admission.run_finished_at
            or attempt.status not in {"running", "waiting", "queued"}
        ):
            raise PermissionError
        job, catalog = await bound_catalog(db, attempt, row, backend)
        if callback_connector(job, catalog) != event.connector_id:
            raise PermissionError
        if row.state == "submitting":
            # The unconfirmed observation cannot settle a job. Bind a poll hint
            # to the claimed remote ID and ask the provider to retry.
            binding["early_remote_id"] = event.remote_id
            row.binding_ciphertext = await backend.encrypt(json.dumps(binding).encode())
            return Response(status_code=425, headers={"Retry-After": "1"})
        if not row.receipt_ciphertext:
            raise PermissionError
        receipt = json.loads(await backend.decrypt(row.receipt_ciphertext))
        if pointer(receipt, job.submit.remote_id) != event.remote_id:
            raise PermissionError
        binding["last_callback"] = [event.event_id, signature]
        row.binding_ciphertext = await backend.encrypt(json.dumps(binding).encode())
        data = event.observation if authoritative else None
        if data is None:
            row.next_check_at = now
            return None
        validate_data(data, catalog.schemas[job.observe.tool].get("output_schema"))
        state = job.classify(data)
        if state == "needs_review":
            raise ValueError
        if state == "tracking" or row.observation_ciphertext:
            return None
        observed = await backend.encrypt(json.dumps(data, allow_nan=False).encode())
        row.monitor_epoch += 1
        if state == "ready" and isinstance(job.result, Operation):
            download_args(catalog, job.result, receipt, data)
            if expiring(receipt) or expiring(data):
                # Let the regular monitor claim and download outside this transaction.
                row.observation_ciphertext = observed
                row.next_check_at = now
                row.lease_until = None
                return None
        await complete_observation(db, row, attempt, admission, state, observed, now)
        return attempt.run_id


@router.post("/tool-jobs/callback", status_code=204)
async def receive(request: Request) -> Response:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        event = Callback.model_validate_json(body)
        policy = callback_policy(event.connector_id)
        if not policy:
            raise PermissionError
        signature = hmac.digest(policy["secret"].encode(), body, "sha256").hex()
        supplied = request.headers.get("X-Cubeplex-Signature", "")
        if not hmac.compare_digest(signature.encode(), supplied.encode()):
            raise PermissionError
        if abs(datetime.now(UTC).timestamp() - event.timestamp) > 300:
            raise PermissionError
        run_id = await _apply(event, signature, policy.get("authoritative") is True)
    except (LookupError, ValueError, PermissionError):
        raise HTTPException(403) from None
    if isinstance(run_id, Response):
        return run_id
    if run_id:
        await asyncio.gather(notify_worker(run_id), notify_worker(DISPATCH_WAKE))
    return Response(status_code=204)
