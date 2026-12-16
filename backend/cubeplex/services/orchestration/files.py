"""Only a committed operation allows access to an immutable object."""

from hashlib import sha256
from typing import Any, Literal

from fastapi import HTTPException
from sqlmodel import col, select

from cubeplex.models import AgentTask, FileOperation
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.utils.time import utc_isoformat


def audit(op: FileOperation) -> dict[str, Any]:
    return {
        "operation_id": op.id,
        "actor_user_id": op.actor_user_id,
        "task_id": op.task_id,
        "instance_id": op.instance_id,
        "attempt_id": op.attempt_id,
        "operation": op.operation,
        "recipient_id": op.recipient_id,
        "file_id": op.file_id,
        "name": op.name,
        "expected_version": op.expected_version,
        "previous_version": op.previous_version,
        "version": op.version,
        "outcome": op.outcome,
        "created_at": utc_isoformat(op.created_at),
    }


async def authorized_version(
    scope: TaskScope, file_id: str, version: int, reader: AgentTask | None = None
) -> FileOperation:
    op = await scope.db.scalar(
        select(FileOperation).where(
            FileOperation.org_id == scope.ctx.org_id,
            FileOperation.workspace_id == scope.ctx.workspace_id,
            FileOperation.actor_user_id == scope.ctx.user.id,
            FileOperation.file_id == file_id,
            FileOperation.version == version,
        )
    )
    if not op or not op.object_key or (reader and op.root_task_id != reader.root_task_id):
        raise HTTPException(404)
    task, attempt = await scope.load(op.task_id)
    if task.cancelled or attempt.id != op.attempt_id:
        raise HTTPException(404)
    return op


async def latest(scope: TaskScope, task: AgentTask, name: str) -> FileOperation | None:
    op = await scope.db.scalar(
        select(FileOperation)
        .where(
            FileOperation.root_task_id == task.root_task_id,
            FileOperation.name == name,
            col(FileOperation.version).is_not(None),
        )
        .order_by(col(FileOperation.version).desc())
        .limit(1)
    )
    if op:
        await scope.load(op.task_id)
    return op


async def record_transfer(
    scope: TaskScope,
    task_id: str,
    *,
    file_id: str,
    version: int,
    recipient_id: str,
    operation_id: str,
    outcome: Literal["success", "failed", "unknown"],
) -> None:
    """Audit an external operation in the adapter transaction, after its outbound policy check."""
    task, attempt = await scope.load(task_id)
    op = await authorized_version(scope, file_id, version, task)
    key = sha256(
        f"transfer:{operation_id}:{file_id}:{version}:{recipient_id}:{outcome}".encode()
    ).hexdigest()
    previous = await scope.db.scalar(
        select(FileOperation).where(
            FileOperation.attempt_id == attempt.id, FileOperation.call_key == key
        )
    )
    if previous:
        return
    scope.db.add(
        FileOperation(
            org_id=task.org_id,
            workspace_id=task.workspace_id,
            task_id=task.id,
            root_task_id=task.root_task_id,
            attempt_id=attempt.id,
            instance_id=attempt.instance_id,
            actor_user_id=task.actor_user_id,
            call_key=key,
            file_id=file_id,
            name=op.name,
            operation="transfer",
            recipient_id=recipient_id,
            expected_version=version,
            previous_version=version,
            outcome=outcome,
        )
    )
    await scope.db.flush()
