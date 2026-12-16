"""One immutable, producer-bound envelope per successful attempt."""

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import AgentResult, AgentTask, ExecutionAttempt, FileOperation
from cubeplex.streams.conversation_events import append_event

INLINE_BYTES = 4096


def output(content: str) -> tuple[str, Any]:
    try:
        data = json.loads(content)
        if isinstance(data, (dict, list)):
            json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
            return "json", data
    except (ValueError, RecursionError):
        pass
    return "text", content


async def store_result(db: AsyncSession, task: AgentTask, a: ExecutionAttempt) -> str:
    files = await db.scalars(
        select(FileOperation)
        .where(
            FileOperation.attempt_id == a.id,
            FileOperation.org_id == task.org_id,
            FileOperation.workspace_id == task.workspace_id,
            col(FileOperation.object_key).is_not(None),
        )
        .order_by(col(FileOperation.created_at), col(FileOperation.id))
    )
    kind, data = output(task.result or "")
    result = AgentResult(
        org_id=task.org_id,
        workspace_id=task.workspace_id,
        task_id=task.id,
        attempt_id=a.id,
        goal_revision=task.goal_revision,
    )
    result.envelope = {
        "result_id": result.id,
        "type": kind,
        "schema_version": "1",
        "producer": {"instance_id": a.instance_id, "attempt_id": a.id},
        "data": data,
        "validation": {"source": "unknown", "status": "unknown"},
        "artifacts": [{"file_id": op.file_id, "version": op.version} for op in files],
    }
    db.add(result)
    task.result_ref = result.id
    event: dict[str, Any] = {
        "status": "completed",
        "goal_revision": task.goal_revision,
        "result_ref": result.id,
    }
    if len(json.dumps(result.envelope, ensure_ascii=False).encode()) <= INLINE_BYTES:
        event["result"] = result.envelope
    await append_event(
        db,
        task.conversation_id,
        event_type="task_updated",
        actor_user_id=task.actor_user_id,
        task_id=task.id,
        attempt_id=a.id,
        session_id=a.session_id,
        run_id=a.run_id,
        instance_id=a.instance_id,
        data=event,
    )
    return json.dumps({"result_ref": result.id, "artifacts": result.envelope["artifacts"]})
