"""Resolve a supervisor's field references under the current decision lease."""

import json
import re
from hashlib import sha256
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlmodel import col, select

from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models import AgentTask, ExecutionAttempt
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.services.orchestration.delegation import Assignment, Delegate, handoff
from cubeplex.services.orchestration.files import authorized_version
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


async def step_inputs(
    scope: TaskScope,
    parent: AgentTask,
    source: ExecutionAttempt,
    agent_id: str,
    fields: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], set[str]]:
    from cubeplex.services.agent_adapters.dify import absent, managed_refs

    if len(fields) > 32:
        raise PermissionError("Too many fields")
    references = fields.copy()
    files: dict[str, Any] = {}
    inherited: set[str] = set()
    inputs = source.intent.get("route", {}).get("inputs")
    revision_id = source.intent.get("worker_revisions", {}).get(agent_id)
    if revision_id and (fields or inputs):
        roles = RoleRepository(scope.db, org_id=parent.org_id, workspace_id=parent.workspace_id)
        worker = await roles.revision(agent_id, revision_id)
        if worker.snapshot.get("protocol") == "agent":
            # Only the pinned specialist's declared fields may leave the parent task.
            form = worker.snapshot["last_check"]["capabilities"]["user_input_form"]
            for field in form:
                widget, spec = next(iter(field.items()))
                name = spec["variable"]
                if widget in ("file", "file-list") and name in references:
                    raw = references.pop(name)
                    try:
                        refs = managed_refs(widget, raw)
                    except ValueError:
                        raise PermissionError("Expected a managed file version") from None
                    for ref in refs:
                        await authorized_version(scope, ref["file_id"], ref["version"], parent)
                    files[name] = raw
                if inputs and not absent(inputs.get(name)):
                    inherited.add(name)
    values, deliveries = await resolve_fields(scope, parent, references)
    values.update(files)
    values.update({name: inputs[name] for name in inherited})
    return values, deliveries, inherited


async def dispatch_step(
    scope: TaskScope,
    parent: AgentTask,
    proposal: Assignment,
    snapshot: LLMSnapshot,
    *,
    external: bool,
    reason: str,
    required: bool,
    replaces: str | None,
    continue_task_id: str | None = None,
) -> dict[str, Any]:
    if replaces:
        old, failed = await scope.load(replaces)
        if (
            old.parent_task_id != parent.id
            or failed.intent.get("supervisor_step", {}).get("revision") != parent.goal_revision
            or failed.status != "failed"
            or failed.agent_id == proposal.agent_id
        ):
            raise PermissionError("Expected a failed lookup in this goal")

        roles = RoleRepository(scope.db, org_id=parent.org_id, workspace_id=parent.workspace_id)
        profile = await roles.revision(
            failed.intent["superagent_id"], failed.intent["profile_revision_id"]
        )
        rules = profile.snapshot.get("risk_rules", {})
        worker = await roles.revision(failed.agent_id, failed.intent["revision_id"])
        actions = [f"{failed.agent_id}/{name}" for name in worker.snapshot.get("tools", [])]
        if "external_operation" in failed.intent:
            actions.append(failed.agent_id)
        if any(rules.get(action) != "read" for action in actions):
            raise PermissionError("Only read-only lookups may be replaced")
    fields = proposal.inputs or {}
    source = await scope.db.get(ExecutionAttempt, parent.attempt_id)
    if not source:
        raise PermissionError
    values, deliveries, _ = await step_inputs(scope, parent, source, proposal.agent_id, fields)
    # Keep wording and model-selected step names out of the business identity.
    # A fresh source permits recalculation but cannot repeat the same remote write.
    identity: list[Any] = [proposal.agent_id, values]
    if proposal.attachment:
        identity.append(proposal.attachment.model_dump())
    if continue_task_id:
        from cubeplex.services.write_approval import consent_policy

        prior, completed = await scope.load(continue_task_id)
        if (
            not external
            or replaces
            or prior.parent_task_id != parent.id
            or prior.root_task_id != parent.root_task_id
            or completed.agent_id != proposal.agent_id
            or completed.intent.get("supervisor_step", {}).get("revision") != parent.goal_revision
            or not prior.result_ref
        ):
            raise PermissionError("Expected a completed step from this worker and goal")
        # Never let a new session reference bypass the existing business-write identity.
        _, writes = await consent_policy(
            scope.db, completed, parent.actor_user_id, proposal.agent_id, values
        )
        if writes:
            raise PermissionError("Only read and draft steps can continue a conversation")
        await authorized_result(scope, prior.result_ref, parent)
        identity.append(continue_task_id)
    roles = RoleRepository(scope.db, org_id=parent.org_id, workspace_id=parent.workspace_id)
    profile = await roles.revision(
        source.intent["superagent_id"], source.intent["profile_revision_id"]
    )
    risk = profile.snapshot.get("risk_rules", {}).get(proposal.agent_id)
    if not external or risk in {"read", "draft"}:
        identity.extend(
            [
                parent.goal_revision,
                fields or proposal.content.strip(),
                required,
                replaces,
                sorted(deliveries.values()),
            ]
        )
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
    starts = sorted(set(proposal.start_after).union(deliveries))
    submits = sorted(set(proposal.submit_after))
    for dependency in set(starts + submits):
        if dependency.startswith("$"):
            raise PermissionError("Only earlier steps may be dependencies")
        dep, producer = await scope.load(dependency)
        if (
            producer.status in {"failed", "cancelled"}
            or dep.parent_task_id != parent.id
            or dep.root_task_id != parent.root_task_id
            or dep.cancelled
            or producer.intent.get("supervisor_step", {}).get("revision") != parent.goal_revision
        ):
            raise PermissionError("Expected a current dependency in this goal")
    if existing:
        task, attempt = await scope.load(existing)
        step = attempt.intent["supervisor_step"]
        if step.get("replaces") != replaces or step.get("required") != required:
            raise PermissionError("Cannot change the purpose of an approved task")
        if sorted(task.start_after) != starts or sorted(task.submit_after) != submits:
            raise PermissionError("Cannot replace approved dependencies")
        return await scope.project(task, attempt)
    body = Delegate(
        agent_id=proposal.agent_id,
        content=proposal.content,
        inputs=values or None,
        attachment=proposal.attachment,
        start_after=starts,
        submit_after=submits,
        client_message_id=key,
    )
    if continue_task_id or (external and proposal.attachment):
        from cubeplex.services.agent_adapters.registry import ExternalRequest, admit

        request = ExternalRequest(**body.model_dump(), continue_task_id=continue_task_id)
        child = await admit(scope, parent.id, request, snapshot)
    else:
        child = await handoff(scope, parent.id, body, snapshot)
    _, attempt = await scope.load(child["task_id"])
    attempt.intent = {
        **attempt.intent,
        "supervisor_root_id": parent.id,
        "supervisor_step": {
            "revision": parent.goal_revision,
            "reason": reason,
            "required": required,
            "replaces": replaces,
            "continue_task_id": continue_task_id,
            "inputs": fields,
            "deliveries": sorted(deliveries.values()),
            "step_id": child["task_id"],
            "key": key,
        },
    }
    source.intent = {**source.intent, "idle_decisions": 0}
    await scope.db.flush()
    return child
