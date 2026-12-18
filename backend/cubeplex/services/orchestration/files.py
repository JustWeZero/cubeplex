"""Only a committed operation allows access to an immutable object."""

from hashlib import sha256
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import AgentTask, ExecutionAttempt, FileOperation
from cubeplex.models.attachment import Attachment
from cubeplex.models.public_id import PREFIX_MANAGED_FILE, generate_public_id
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.utils.time import utc_isoformat


async def bind_uploads(
    db: AsyncSession, task: AgentTask, attempt: ExecutionAttempt, ids: tuple[str, ...]
) -> None:
    # Admission has locked these immutable uploads. Preserve message order, even for duplicates.
    heads: dict[str, tuple[str, int]] = {}
    references = []
    for uid in dict.fromkeys(ids):
        row = await db.get(Attachment, uid)
        if (
            not row
            or row.status != "attached"
            or row.conversation_id != task.conversation_id
            or row.uploader_user_id != task.actor_user_id
            or row.org_id != task.org_id
            or row.workspace_id != task.workspace_id
        ):
            raise PermissionError
        name = row.filename
        if len(name) > 160:
            name = name[:140] + "-" + sha256(name.encode()).hexdigest()[:16]
        file_id, previous = heads.get(name, (generate_public_id(PREFIX_MANAGED_FILE), 0))
        heads[name] = file_id, previous + 1
        db.add(
            FileOperation(
                org_id=task.org_id,
                workspace_id=task.workspace_id,
                task_id=task.id,
                root_task_id=task.id,
                attempt_id=attempt.id,
                instance_id=attempt.instance_id,
                actor_user_id=task.actor_user_id,
                call_key="upload:" + uid,
                file_id=file_id,
                name=name,
                operation="modify" if previous else "create",
                expected_version=previous,
                previous_version=previous,
                version=previous + 1,
                object_key=row.object_key,
                outcome="success",
            )
        )
        references.append({"name": name, "file_id": file_id, "version": previous + 1})
    attempt.intent = {**attempt.intent, "managed_inputs": references}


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
    # An inbox wake replaces the attempt while retaining the same user inputs.
    retained = op.call_key.startswith("upload:") and any(
        ref["file_id"] == file_id and ref["version"] == version
        for ref in attempt.intent.get("managed_inputs", [])
    )
    if task.cancelled or (attempt.id != op.attempt_id and not retained):
        raise HTTPException(404)
    if op.call_key.startswith("upload:"):
        upload = await scope.db.get(Attachment, op.call_key.removeprefix("upload:"))
        if (
            not upload
            or upload.status != "attached"
            or upload.object_key != op.object_key
            or upload.uploader_user_id != task.actor_user_id
            or upload.conversation_id != task.conversation_id
            or upload.workspace_id != task.workspace_id
            or upload.org_id != task.org_id
        ):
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
    """Audit a version after checking the recipient policy."""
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
