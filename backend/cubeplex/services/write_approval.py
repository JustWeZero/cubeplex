"""Bind a single business action to the active goal, principal and exact delivery."""

import json
import re
import time
from typing import Any

from cubeloop.hitl.types import AskRequest, HitlRequest, Option, Question
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.models import AgentTask, ExecutionAttempt
from cubeplex.repositories.agent_role import RoleRepository
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository, ExecutionLease
from cubeplex.services.agent_adapters.registry import fingerprint


def requires_consent(risk: str, *, restricted: bool, trial: bool) -> bool:
    if risk in {"read", "draft"}:
        return False
    if restricted or risk == "deny":
        raise PermissionError("Write outside authorized scope")
    return trial or risk != "allow"


async def consent_policy(
    db: AsyncSession, attempt: ExecutionAttempt, actor: str, action: str, inputs: Any
) -> tuple[str | None, bool]:
    task = await db.get(AgentTask, attempt.task_id)
    root = await db.get(AgentTask, task.root_task_id) if task else None
    if not task or not root or task.attempt_id != attempt.id:
        raise PermissionError
    for row in (root, task):
        if (
            row.cancelled
            or row.actor_user_id != actor
            or row.conversation_id != attempt.conversation_id
            or row.workspace_id != attempt.workspace_id
            or row.org_id != attempt.org_id
        ):
            raise PermissionError
    source = await db.get(ExecutionAttempt, root.attempt_id)
    if not source:
        raise PermissionError
    restricted = bool(source.intent.get("route", {}).get("read_only")) or bool(
        re.search(
            r"只读|仅起草|只起草|只草拟|(?:不要|不得|禁止|不能|请勿|严禁|别)(?:直接|实际|对外)?"
            r"(?:发送|提交|发出|付款|支付|删除|修改|写入|更新)|"
            r"\b(?:read.only|draft only|(?:do not|don't|never|no) "
            r"(?:send|submit|pay|delete|modify|write|update))",
            source.intent["content"],
            re.I,
        )
    )
    roles = RoleRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
    profile = attempt.intent["superagent_id"]
    live = await roles.for_use(profile, actor, attempt.conversation_id)
    if not live or not (live.active_revision_id or source.intent.get("trial_id")):
        raise PermissionError
    confirm = False
    writes = False
    for revision in {attempt.intent["profile_revision_id"], live.active_revision_id}:
        if not revision:
            continue
        published = await roles.revision(profile, revision)
        rule = published.snapshot.get("risk_rules", {}).get(action, "confirm")
        writes |= rule not in {"read", "draft"}
        confirm |= requires_consent(
            rule, restricted=restricted, trial=bool(source.intent.get("trial_id"))
        )
    if not confirm:
        return None, writes
    key = "write-" + fingerprint(
        [
            actor,
            root.id,
            root.goal_revision,
            source.intent["content"],
            task.goal_revision,
            attempt.id,
            attempt.agent_id,
            action,
            inputs,
        ]
    )
    return key, writes


def question(key: str, recipient: str, inputs: Any) -> Question:
    data = json.dumps(inputs, ensure_ascii=False, sort_keys=True)
    return Question(
        key=key,
        prompt=f"Allow one call to {recipient}? This may change external data.\n{data}",
        options=[Option(label="Deny", value="deny"), Option(label="Approve", value="approve")],
    )


async def external_question(
    db: AsyncSession, lease: ExecutionLease, actor: str, answer: dict[str, Any] | None
) -> HitlRequest | None:
    from cubeplex.services.agent_adapters.execution import operation

    attempt = await ExecutionAttemptRepository(db).lock_owned(lease)
    if not attempt:
        raise PermissionError
    op = await operation(db, lease, attempt.intent["external_operation"])
    if op.state != "pending":
        raise PermissionError
    fields = {
        "content": attempt.intent["content"],
        "inputs": attempt.intent["route"].get("inputs"),
        "answers": (op.delivery or {}).get("answers"),
        "file": op.file_id,
        "version": op.version,
        "accept_extracted_text": (op.delivery or {}).get("accept_extracted_text", False),
    }
    key, _ = await consent_policy(
        db,
        attempt,
        actor,
        attempt.agent_id,
        [op.id, op.target, op.binding_hash, op.remote_user, op.remote_session, fields],
    )
    if answer:
        if answer["question_id"] != key or answer["answers"] != {"decision": "approve"}:
            raise PermissionError("Denied or changed delivery")
        return None
    if not key:
        return None
    roles = RoleRepository(db, org_id=attempt.org_id, workspace_id=attempt.workspace_id)
    worker = await roles.revision(attempt.agent_id, attempt.intent["revision_id"])
    recipient = f"{worker.snapshot.get('name', '')} ({attempt.agent_id}, {op.target})"
    return HitlRequest(
        question_id=key,
        thread_id=attempt.session_id,
        created_at=time.time(),
        payload=AskRequest(questions=[question("decision", recipient, fields)]),
    )
