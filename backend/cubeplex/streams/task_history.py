"""Root history projected from authorized, committed events only."""

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex import db
from cubeplex.auth.context import RequestContext
from cubeplex.models import AgentDelivery, AgentMessage, AgentResult, AgentTask, ExecutionAttempt
from cubeplex.models.agent_role import AgentPolicy, AgentRevision
from cubeplex.models.conversation_event import ConversationEvent
from cubeplex.models.conversation_execution import ConversationExecutionAdmission
from cubeplex.repositories.agent_access import policy_permits
from cubeplex.streams.conversation_view import ConversationView
from cubeplex.utils.time import utc_isoformat


async def timeline(
    ctx: RequestContext,
    root: str,
    after: int,
    through: int | None,
    limit: int | None,
    *,
    include_candidates: bool = False,
) -> dict[str, Any]:
    async with db.async_session_maker() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        cid = await session.scalar(
            select(AgentTask.conversation_id).where(
                AgentTask.id == root,
                AgentTask.root_task_id == root,
                AgentTask.org_id == ctx.org_id,
                AgentTask.workspace_id == ctx.workspace_id,
                AgentTask.actor_user_id == ctx.user.id,
            )
        )
        if not cid:
            raise HTTPException(404)
        view = ConversationView(cid, ctx)
        conv = await view.authorize(session)
        attempts = (
            view.attempts()
            .where(
                ConversationExecutionAdmission.execution_generation == conv.execution_generation,
                col(ConversationExecutionAdmission.revoked_at).is_(None),
            )
            .with_only_columns(col(ExecutionAttempt.id))
        )
        tasks = {
            t.id: t
            for t in await session.scalars(
                select(AgentTask).where(
                    AgentTask.conversation_id == cid,
                    AgentTask.root_task_id == root,
                    AgentTask.actor_user_id == ctx.user.id,
                    col(AgentTask.attempt_id).in_(attempts),
                )
            )
        }
        if root not in tasks or conv.execution_closed_at:
            raise HTTPException(404)
        end = conv.event_cursor if through is None else through
        if end > conv.event_cursor or after > end:
            raise HTTPException(409, "snapshot_required")
        if after and await session.scalar(
            select(ConversationEvent.id)
            .where(
                ConversationEvent.conversation_id == cid,
                ConversationEvent.event_type == "visibility_changed",
                ConversationEvent.durable_seq > end,
            )
            .limit(1)
        ):
            raise HTTPException(409, "snapshot_required")
        # Count before filtering. Holes in the authorized projection are normal.
        retained = await session.scalar(
            select(func.count())
            .select_from(ConversationEvent)
            .where(ConversationEvent.conversation_id == cid, ConversationEvent.durable_seq <= end)
        )
        complete = retained == end and end > 0
        events = (
            select(ConversationEvent)
            .where(
                ConversationEvent.conversation_id == cid,
                ConversationEvent.actor_user_id == ctx.user.id,
                col(ConversationEvent.attempt_id).in_(attempts),
                col(ConversationEvent.task_id).in_(tasks.keys()),
                ConversationEvent.durable_seq <= end,
            )
            .order_by(col(ConversationEvent.durable_seq))
        )
        items: list[dict[str, Any]] = []
        outputs: dict[str, Any] = {}
        cursor = after
        while True:
            batch = (
                await session.scalars(
                    events.where(ConversationEvent.durable_seq > cursor).limit(
                        500 if limit is None else limit + 1
                    )
                )
            ).all()
            if not batch:
                break
            deliveries = await visible_deliveries(
                session,
                tasks,
                [
                    e.data["delivery_id"]
                    for e in batch
                    if e.event_type == "inbox_updated"
                    and isinstance(e.data.get("delivery_id"), str)
                ],
            )
            for event in batch:
                cursor = event.durable_seq
                task = tasks[str(event.task_id)]
                data = event_fields(event)
                if event.event_type == "inbox_updated":
                    delivery = deliveries.get(str(event.data.get("delivery_id")))
                    if not delivery or delivery["recipient_task_id"] != task.id:
                        complete = False
                        continue
                    data.update(delivery)
                if "result_ref" in event.data:
                    if envelope := await current_result(session, task, event):
                        if limit is None:
                            outputs[str(task.result_ref)] = envelope.get("data")
                        data["result_ref"] = task.result_ref
                        final_fields(event, data, envelope)
                    else:
                        complete = False
                if task.parent_task_id in tasks:
                    data["parent_task_id"] = task.parent_task_id
                if limit is not None and len(items) == limit:
                    return {
                        "items": items,
                        "through": str(end),
                        "next_cursor": items[-1]["sequence"],
                        "has_more": True,
                        "history_complete": complete,
                    }
                items.append(
                    {
                        "event_id": event.id,
                        "sequence": str(cursor),
                        "type": event.event_type,
                        "occurred_at": utc_isoformat(event.created_at),
                        "schema_version": 1,
                        "root_task_id": root,
                        "conversation_id": cid,
                        "task_id": event.task_id,
                        "attempt_id": event.attempt_id,
                        "instance_id": event.instance_id,
                        "session_id": event.session_id,
                        "run_id": event.run_id,
                        "data": data,
                    }
                )
        page = {
            "items": items,
            "through": str(end),
            "next_cursor": str(end),
            "has_more": False,
            "history_complete": complete and (after > 0 or bool(items)),
        }

        if limit is not None:
            return page
        replay = reconstruct(page)
        # Only attempts already visible at this cursor can supply input or version.
        nodes = {n["attempt_id"]: n.copy() for n in replay["nodes"]}
        runs = await session.execute(
            select(ExecutionAttempt, AgentRevision)
            .outerjoin(
                AgentRevision,
                col(AgentRevision.id) == col(ExecutionAttempt.intent)["revision_id"].as_string(),
            )
            .where(col(ExecutionAttempt.id).in_(nodes.keys()))
        )
        for run, revision in runs:
            node = nodes[run.id]
            node.update(agent_id=run.agent_id, version=run.agent_version)
            if revision and revision.agent_id == run.definition_id:
                node.update(name=revision.snapshot.get("name"), version=revision.version)
            if not run.intent.get("inbox_for"):
                node["input"] = run.intent.get("content")
            if node.get("result_ref") in outputs:
                node["output"] = outputs[node["result_ref"]]
        replay["nodes"] = list(nodes.values())
        if include_candidates:
            initial = next(
                (e for e in items if e["task_id"] == root and e["type"] == "run_queued"), None
            )
            if initial:
                attempt = await session.get(ExecutionAttempt, initial["attempt_id"])
                revisions = attempt.intent.get("worker_revisions") if attempt else None
                if isinstance(revisions, dict):
                    await add_candidates(session, ctx, replay["nodes"], revisions)
                else:
                    replay["history_complete"] = False
        return replay


async def add_candidates(
    session: AsyncSession,
    ctx: RequestContext,
    nodes: list[dict[str, Any]],
    revisions: dict[str, str],
) -> None:
    participants = {n.get("agent_id") for n in nodes}
    remaining = [revision for agent, revision in revisions.items() if agent not in participants]
    if not remaining:
        return
    rows = await session.scalars(
        select(AgentRevision)
        .join(AgentPolicy, col(AgentPolicy.agent_id) == col(AgentRevision.agent_id))
        .where(
            AgentRevision.org_id == ctx.org_id,
            AgentRevision.workspace_id == ctx.workspace_id,
            col(AgentRevision.id).in_(remaining),
            policy_permits(ctx.org_id, ctx.workspace_id, ctx.user.id),
        )
        .order_by(col(AgentRevision.agent_id))
    )
    for row in rows:
        nodes.append(
            {
                "candidate": True,
                "agent_id": row.agent_id,
                "version": row.version,
                "name": row.snapshot.get("name"),
            }
        )


async def visible_deliveries(
    session: AsyncSession, tasks: dict[str, AgentTask], ids: list[str]
) -> dict[str, dict[str, str]]:
    if not ids:
        return {}
    rows = await session.execute(
        select(AgentDelivery, AgentMessage)
        .join(AgentMessage, col(AgentMessage.id) == col(AgentDelivery.message_id))
        .where(
            col(AgentDelivery.id).in_(ids),
            or_(
                col(AgentMessage.expires_at).is_(None),
                col(AgentMessage.expires_at) > datetime.now(UTC),
            ),
        )
    )
    result = {}
    for delivery, message in rows:
        source = tasks.get(message.source_task_id)
        target = tasks.get(delivery.recipient_task_id)
        if (
            source
            and target
            and not source.cancelled
            and not target.cancelled
            and source.goal_revision == message.source_revision
        ):
            result[delivery.id] = {
                "delivery_id": delivery.id,
                "message_id": message.id,
                "source_task_id": source.id,
                "recipient_task_id": target.id,
                "kind": message.kind,
            }
    return result


def reconstruct(page: dict[str, Any]) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    steps: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    items = page["items"]
    complete = page["history_complete"]
    for event in items:
        task = event["task_id"]
        attempt = event["attempt_id"]
        data = event["data"]
        if attempt not in steps:
            # enqueue_attempt records a new attempt on an existing task via task_updated.
            resumed = (
                task in nodes
                and event["type"] == "task_updated"
                and data.get("status") in ("queued", "blocked")
            )
            if event["type"] != "run_queued" and not resumed:
                complete = False
            steps[attempt] = {
                "task_id": task,
                "attempt_id": attempt,
                "instance_id": event["instance_id"],
                "first_seen": event["occurred_at"],
            }
        if task not in nodes and (parent := data.get("parent_task_id")) in nodes:
            edges.append({"kind": "delegate", "source_task_id": parent, "recipient_task_id": task})
        step = steps[attempt]
        step["last_seen"] = event["occurred_at"]
        step.update(
            {k: data[k] for k in ("agent_id", "status", "goal_revision", "result_ref") if k in data}
        )
        nodes[task] = step
        if event["type"] == "inbox_updated":
            edges.append({**data, "sequence": event["sequence"]})
    return {
        "as_of": page["through"],
        "nodes": list(nodes.values()),
        "edges": edges,
        "steps": list(steps.values()),
        "selected_event": items[-1] if items else None,
        "history_complete": complete,
    }


def event_fields(event: ConversationEvent) -> dict[str, Any]:
    data = {
        k: event.data[k]
        for k in ("status", "agent_id", "goal_revision", "kind", "approval_id")
        if k in event.data and isinstance(event.data[k], (str, int))
    }
    if event.event_type == "tool_activity":
        data.update({k: event.data[k] for k in ("name", "position", "reason") if k in event.data})
    if event.event_type == "operation_reconciled":
        keys = (
            "operation_id",
            "state",
            "state_version",
            "actor",
            "at",
            "action",
            "conclusion",
            "evidence_ref",
        )
        data.update({k: event.data[k] for k in keys if k in event.data})
    if event.event_type == "execution_finished":
        final_keys = ("business_status", "schema_version", "stats")
        data.update({k: event.data[k] for k in final_keys if k in event.data})
        if "result_ref" not in event.data:
            data["unmet_requirements"] = event.data.get("unmet_requirements", [])
    return data


def final_fields(event: ConversationEvent, data: dict[str, Any], envelope: dict[str, Any]) -> None:
    if event.event_type == "execution_finished":
        data["final_result_ref"] = data["result_ref"]
        data["unmet_requirements"] = envelope.get("unmet_requirements", [])


async def current_result(
    session: AsyncSession, task: AgentTask, event: ConversationEvent
) -> dict[str, Any] | None:
    if task.cancelled or not task.result_ref or event.data.get("result_ref") != task.result_ref:
        return None
    envelope = await session.scalar(
        select(AgentResult.envelope).where(
            AgentResult.id == task.result_ref,
            AgentResult.task_id == task.id,
            AgentResult.attempt_id == event.attempt_id,
            AgentResult.attempt_id == task.attempt_id,
            AgentResult.goal_revision == task.goal_revision,
        )
    )

    return envelope if isinstance(envelope, dict) else None


async def live_fields(
    session: AsyncSession, view: ConversationView, event: ConversationEvent
) -> dict[str, Any]:
    if event.event_type in {
        "execution_finished",
        "operation_reconciled",
    } and not await session.scalar(view.attempts().where(ExecutionAttempt.id == event.attempt_id)):
        return {}
    data = event_fields(event)
    if event.task_id and (
        event.event_type == "task_updated" or event.event_type.startswith("run_")
    ):
        from cubeplex.services.orchestration.tasks import job_summary

        attempt = await session.scalar(
            view.attempts().where(ExecutionAttempt.id == event.attempt_id)
        )
        if attempt and attempt.intent.get("has_tool_jobs"):
            data.update(await job_summary(session, attempt, view.ctx.user.id))
            data["status"] = attempt.status
    if event.event_type in {"approval_requested", "approval_resolved"}:
        data.update(
            {
                key: event.data[key]
                for key in ("question_id", "version", "payload")
                if key in event.data
            }
        )
    if "result_ref" in event.data and event.task_id:
        task = await session.get(AgentTask, event.task_id)
        if task and (envelope := await current_result(session, task, event)):
            data["result_ref"] = task.result_ref
            final_fields(event, data, envelope)
            if "result" in event.data:
                data["result"] = envelope
    if event.event_type == "inbox_updated":
        delivery_id = str(event.data.get("delivery_id"))
        source = select(AgentMessage.source_task_id).where(
            AgentMessage.id == event.data.get("message_id")
        )
        tasks = {
            t.id: t
            for t in await session.scalars(
                select(AgentTask).where(
                    col(AgentTask.attempt_id).in_(
                        view.attempts().with_only_columns(col(ExecutionAttempt.id))
                    ),
                    or_(col(AgentTask.id) == event.task_id, col(AgentTask.id).in_(source)),
                )
            )
        }
        deliveries = await visible_deliveries(session, tasks, [delivery_id])
        if delivery_id in deliveries:
            data.update({k: deliveries[delivery_id][k] for k in ("delivery_id", "message_id")})
    return data
