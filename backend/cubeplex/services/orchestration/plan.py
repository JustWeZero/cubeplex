"""Resolve a supervisor's field references under the current decision lease."""

import json
import re
from hashlib import sha256
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlmodel import col, select

from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import AgentTask, ExecutionAttempt
from cubeplex.services.orchestration.delegation import Assignment, Delegate, handoff
from cubeplex.services.orchestration.results import authorized_result
from cubeplex.services.orchestration.tasks import TaskScope


class ResultField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_ref: str = Field(min_length=1, max_length=20, pattern=r"^[a-zA-Z0-9-]+$")
    path: str = Field(max_length=512)


def scalar(data: Any, path: str) -> str | int | float | bool:
    if path and not path.startswith("/"):
        raise ValueError
    for part in path.split("/")[1:]:
        if re.search(r"~(?![01])", part):
            raise ValueError
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(data, dict):
            data = data[key]
        elif isinstance(data, list) and re.fullmatch("0|[1-9][0-9]*", key):
            data = data[int(key)]
        else:
            raise ValueError
    if not isinstance(data, str | int | float):
        raise ValueError
    return data


async def resolve_fields(
    scope: TaskScope, parent: AgentTask, fields: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {}
    deliveries: dict[str, str] = {}
    results: dict[str, Any] = {}
    if len(fields) > 32:
        raise PermissionError("Too many fields")
    for name, raw in fields.items():
        try:
            field = ResultField.model_validate(raw)
        except ValidationError:
            raise PermissionError("Expected result_ref and path") from None
        if field.result_ref not in results:
            result = await authorized_result(scope, field.result_ref, parent, deliveries=deliveries)
            results[field.result_ref] = result["data"]
        try:
            values[name] = scalar(results[field.result_ref], field.path)
        except (KeyError, ValueError, IndexError):
            raise PermissionError("Expected a delivered scalar field") from None
    if len(json.dumps(values, ensure_ascii=False).encode()) > 32000:
        raise PermissionError("Selected fields are too large")
    return values, deliveries


async def dispatch_step(
    scope: TaskScope,
    parent: AgentTask,
    proposal: Assignment,
    snapshot: LLMSnapshot,
    *,
    pending: str | None,
    external: bool,
    reason: str,
    required: bool,
) -> dict[str, Any]:
    fields = proposal.inputs or {}
    values, deliveries = await resolve_fields(scope, parent, fields)
    # Keep wording and model-selected step names out of the business identity.
    # A fresh source permits recalculation but cannot repeat the same remote write.
    identity: list[Any] = [proposal.agent_id, values]
    if not external:
        identity.extend([parent.goal_revision, sorted(deliveries.values())])
    key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    # The decision holds the conversation lock. Follow the stable child through retries.
    existing = await scope.db.scalar(
        select(AgentTask.id)
        .join(ExecutionAttempt, col(AgentTask.attempt_id) == ExecutionAttempt.id)
        .where(
            AgentTask.org_id == parent.org_id,
            AgentTask.workspace_id == parent.workspace_id,
            AgentTask.conversation_id == parent.conversation_id,
            AgentTask.parent_task_id == parent.id,
            col(ExecutionAttempt.intent)["supervisor_step"]["key"].as_string() == key,
        )
    )
    if pending and existing != pending:
        raise PermissionError("A delegation is already pending")
    if existing:
        task, attempt = await scope.load(existing)
        return await scope.project(task, attempt)
    body = Delegate(
        agent_id=proposal.agent_id,
        content=proposal.content,
        inputs=values or None,
        start_after=sorted(set(proposal.start_after).union(deliveries)),
        submit_after=sorted(set(proposal.submit_after)),
        client_message_id=key,
    )
    child = await handoff(scope, parent.id, body, snapshot)
    _, attempt = await scope.load(child["task_id"])
    attempt.intent = {
        **attempt.intent,
        "supervisor_root_id": parent.id,
        "supervisor_step": {
            "revision": parent.goal_revision,
            "reason": reason,
            "required": required,
            "inputs": fields,
            "deliveries": sorted(deliveries.values()),
            "key": key,
        },
    }
    await scope.db.flush()
    return child
