"""Resume an unsent operation only for the original actor and current target."""

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlmodel import col, select

from cubeplex.models import ExecutionAttempt, ExecutionDispatch, ExternalOperation, FileOperation
from cubeplex.services.orchestration import limits
from cubeplex.services.orchestration.files import authorized_version
from cubeplex.services.orchestration.tasks import TaskScope

from .dify import managed_refs, valid_input
from .registry import Operations, fingerprint, resolve_operation


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_message_id: str = Field(min_length=1, max_length=128)
    target_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    inputs: dict[str, Any] = {}


async def summary(
    scope: TaskScope, attempt: ExecutionAttempt, op: ExternalOperation
) -> dict[str, Any]:
    item = await resolve_operation(scope.db, attempt, scope.ctx.user.id, op.target)
    delivery = op.delivery or {}
    old = delivery.get("revisions", {})
    changes = [k for k, v in item.revisions().items() if old.get(k) != v]
    missing = {} if changes else delivery.get("missing", {})
    extra: dict[str, Any] = {}
    if any(field["type"] in ("file", "file-list") for field in missing.values()):
        task, _ = await scope.load(op.task_id)
        files = []
        for row in await scope.db.scalars(
            select(FileOperation)
            .where(
                FileOperation.org_id == task.org_id,
                FileOperation.workspace_id == task.workspace_id,
                FileOperation.actor_user_id == task.actor_user_id,
                FileOperation.root_task_id == task.root_task_id,
                col(FileOperation.version).is_not(None),
                col(FileOperation.object_key).is_not(None),
            )
            .order_by(FileOperation.name, col(FileOperation.version).desc())
        ):
            assert row.version
            try:
                await authorized_version(scope, row.file_id, row.version, task)
            except HTTPException:
                continue
            files.append({"name": row.name, "file_id": row.file_id, "version": row.version})
        extra["files"] = files
    return {
        **extra,
        "target_revision": fingerprint([op.id, attempt.lease_epoch, item.digest()]),
        "changes": changes,
        "missing": missing,
    }


async def confirm(scope: TaskScope, task_id: str, body: Confirmation) -> dict[str, Any]:
    task, attempt = await scope.load(task_id)
    db = scope.db
    op = await Operations(db, org_id=task.org_id, workspace_id=task.workspace_id).lookup(task.id)
    if not op or op.attempt_id != attempt.id or not op.delivery or task.cancelled:
        raise HTTPException(409)
    item = await resolve_operation(db, attempt, scope.ctx.user.id, op.target)
    delivery = op.delivery
    requests = delivery.get("confirmations", {})
    receipt = fingerprint(body.model_dump())
    if body.client_message_id in requests:
        if requests[body.client_message_id] != receipt:
            raise HTTPException(409)
        return await scope.project(task, attempt)
    now = datetime.now(UTC)
    revision = fingerprint([op.id, attempt.lease_epoch, item.digest()])
    if (
        attempt.status != "waiting"
        or attempt.deadline <= now
        or op.state not in ("target_changed", "needs_input")
        or revision != body.target_revision
        or op.remote_id
    ):
        raise HTTPException(409)
    changed = item.digest() != op.binding_hash
    missing = {} if changed else delivery.get("missing", {})
    if body.inputs.keys() != missing.keys():
        raise HTTPException(409)
    for key, field in missing.items():
        if not valid_input(field["type"], {**field, "required": True}, body.inputs[key]):
            raise HTTPException(422, "Invalid workflow input")
        if field["type"] in ("file", "file-list"):
            if not item.allow_attachment:
                raise HTTPException(403)
            for ref in managed_refs(field["type"], body.inputs[key]):
                await authorized_version(scope, ref["file_id"], ref["version"], task)
    try:
        admission = await scope.execution.lock_live_admission(attempt.admission_id)
    except (LookupError, ValueError) as exc:
        raise HTTPException(409) from exc
    if admission.run_finished_at:
        raise HTTPException(409)
    if changed:
        op.previous_id = op.remote_session = None
        op.remote_user = attempt.id
    op.binding_hash = item.digest()
    op.state = "pending"
    op.delivery = {
        **delivery,
        "missing": {},
        "revisions": item.revisions(),
        "confirmations": {**requests, body.client_message_id: receipt},
        "answers": {} if changed else {**delivery.get("answers", {}), **body.inputs},
        "resume_epoch": attempt.lease_epoch + 1,
    }
    await db.execute(
        update(ExecutionDispatch)
        .where(
            col(ExecutionDispatch.attempt_id) == attempt.id,
            col(ExecutionDispatch.status) == "claimed",
        )
        .values(status="settled")
    )
    if not await limits.requeue(db, attempt, now):
        raise HTTPException(409)
    db.add(
        ExecutionDispatch(
            org_id=task.org_id,
            workspace_id=task.workspace_id,
            attempt_id=attempt.id,
            expected_generation=admission.execution_generation,
            available_at=now,
        )
    )
    return await scope.project(task, attempt)
