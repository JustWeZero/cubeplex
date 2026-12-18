"""Conversation-serialized publication, authorized fan-out and replay."""

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from cubeplex.models import (
    AgentDelivery,
    AgentMessage,
    AgentSubscription,
    AgentTask,
    ExecutionAttempt,
)
from cubeplex.repositories.agent_access import attempt_permits
from cubeplex.services.orchestration.tasks import TaskScope
from cubeplex.streams.conversation_events import append_event


async def visible(
    db: AsyncSession, owner: AgentTask, other_id: str, *, revision: int | None = None
) -> ExecutionAttempt | None:
    other = await db.scalar(
        select(AgentTask).filter_by(
            id=other_id, org_id=owner.org_id, workspace_id=owner.workspace_id
        )
    )
    if (
        not other
        or other.conversation_id != owner.conversation_id
        or other.actor_user_id != owner.actor_user_id
        or other.cancelled
        or (revision is not None and other.goal_revision != revision)
    ):
        return None
    attempt = await db.scalar(
        select(ExecutionAttempt)
        .where(attempt_permits(owner.org_id, owner.workspace_id, owner.actor_user_id))
        .filter_by(id=other.attempt_id, org_id=owner.org_id, workspace_id=owner.workspace_id)
    )
    if not attempt or attempt.status == "cancelled":
        return None
    return attempt


async def deliver(
    db: AsyncSession,
    source: AgentTask,
    message: AgentMessage,
    recipient: str,
    *,
    wake: bool = False,
) -> None:
    if message.source_revision != source.goal_revision or (
        message.expires_at and message.expires_at <= datetime.now(UTC)
    ):
        return
    target = await visible(db, source, recipient)
    if not target:
        return
    existing = await db.scalar(
        select(AgentDelivery).where(
            AgentDelivery.recipient_task_id == recipient, AgentDelivery.message_id == message.id
        )
    )
    if existing:
        # A child may finish between a passive delegation and the same call
        # opting in. Never reopen a consumed, scheduled or declined delivery.
        if (
            wake
            and target.status == "running"
            and existing.checkpoint_attempt_id == target.id
            and source.parent_task_id == recipient
            and message.client_message_id == f"result:{source.attempt_id}"
            and message.id not in target.intent.get("read_messages", [])
        ):
            existing.checkpoint_attempt_id = None
        return
    delivery = AgentDelivery(
        org_id=source.org_id,
        workspace_id=source.workspace_id,
        recipient_task_id=recipient,
        message_id=message.id,
        checkpoint_attempt_id=None if wake else target.id,
    )
    db.add(delivery)
    await append_event(
        db,
        source.conversation_id,
        event_type="inbox_updated",
        data={"delivery_id": delivery.id, "message_id": message.id},
        actor_user_id=source.actor_user_id,
        attempt_id=target.id,
        task_id=recipient,
        session_id=target.session_id,
        instance_id=target.instance_id,
        run_id=target.run_id,
    )

    if wake:
        from cubeplex.services.orchestration.wake import schedule

        await schedule(db, delivery, message)


async def subscribe(
    scope: TaskScope, target_id: str, source_id: str, topic: str, after: int
) -> str:
    target, attempt = await scope.load(target_id)
    db = scope.db
    if target.cancelled or source_id == target_id or not await visible(db, target, source_id):
        raise HTTPException(404)
    source = await db.scalar(
        select(AgentTask).filter_by(
            id=source_id, org_id=target.org_id, workspace_id=target.workspace_id
        )
    )
    assert source
    row = await db.scalar(
        select(AgentSubscription).where(
            AgentSubscription.source_task_id == source_id,
            AgentSubscription.recipient_task_id == target_id,
            AgentSubscription.topic == topic,
        )
    )
    if not row:
        row = AgentSubscription(
            org_id=source.org_id,
            workspace_id=source.workspace_id,
            source_task_id=source_id,
            recipient_task_id=target_id,
            topic=topic,
        )
        db.add(row)
        await append_event(
            db,
            source.conversation_id,
            event_type="subscription_created",
            data={},
            actor_user_id=target.actor_user_id,
            task_id=target_id,
            attempt_id=attempt.id,
            session_id=attempt.session_id,
            run_id=attempt.run_id,
            instance_id=attempt.instance_id,
        )
    query = select(AgentMessage).where(
        AgentMessage.source_task_id == source_id,
        AgentMessage.kind == "publish",
        AgentMessage.sequence > after,
    )
    if topic:
        query = query.where(AgentMessage.topic == topic)
    if topic == "result":
        query = query.where(col(AgentMessage.client_message_id).startswith("result:"))
    for message in await db.scalars(query.order_by(col(AgentMessage.sequence))):
        await deliver(db, source, message, target_id, wake=True)
    return row.id


async def publish(
    db: AsyncSession,
    source: AgentTask,
    attempt: ExecutionAttempt,
    *,
    kind: str,
    key: str,
    content: str,
    topic: str = "",
    recipient: str | None = None,
    request_id: str | None = None,
    expires_at: datetime | None = None,
) -> AgentMessage:
    if source.cancelled or attempt.status in {"failed", "cancelled"}:
        raise HTTPException(409)
    if request_id:
        request = await db.scalar(
            select(AgentMessage).filter_by(
                id=request_id, org_id=source.org_id, workspace_id=source.workspace_id
            )
        )
        if (
            not request
            or request.kind != "request"
            or request.recipient_task_id != source.id
            or (request.expires_at and request.expires_at <= datetime.now(UTC))
        ):
            raise HTTPException(404)
        recipient = request.source_task_id
        revision = await db.scalar(
            select(AgentTask.goal_revision).filter_by(
                id=recipient,
                org_id=source.org_id,
                workspace_id=source.workspace_id,
                conversation_id=source.conversation_id,
                actor_user_id=source.actor_user_id,
            )
        )
        if revision != request.source_revision:
            raise HTTPException(409, "Request belongs to a previous goal")
    if recipient and (recipient == source.id or not await visible(db, source, recipient)):
        raise HTTPException(404)
    previous = await db.scalar(
        select(AgentMessage).where(
            AgentMessage.source_task_id == source.id, AgentMessage.client_message_id == key
        )
    )
    if previous:
        if (kind, topic, content, request_id, recipient, expires_at) != (
            previous.kind,
            previous.topic,
            previous.content,
            previous.request_id,
            previous.recipient_task_id,
            previous.expires_at,
        ):
            raise HTTPException(409)
        return previous
    if request_id and await db.scalar(
        select(AgentMessage.id).where(AgentMessage.request_id == request_id)
    ):
        raise HTTPException(409)
    seq = await append_event(
        db,
        source.conversation_id,
        event_type="message_published",
        data={"kind": kind},
        actor_user_id=source.actor_user_id,
        attempt_id=attempt.id,
        task_id=source.id,
        session_id=attempt.session_id,
        instance_id=attempt.instance_id,
        run_id=attempt.run_id,
    )
    message = AgentMessage(
        org_id=source.org_id,
        workspace_id=source.workspace_id,
        source_task_id=source.id,
        source_revision=source.goal_revision,
        kind=kind,
        topic=topic,
        content=content,
        sequence=seq,
        client_message_id=key,
        recipient_task_id=recipient,
        request_id=request_id,
        expires_at=expires_at,
    )
    db.add(message)
    await db.flush()
    if recipient:
        recipients = {recipient}
    else:
        # A user message named "result" is an ordinary update, never a completion.
        topics = ("",) if topic == "result" and not key.startswith("result:") else ("", topic)
        recipients = set(
            await db.scalars(
                select(AgentSubscription.recipient_task_id).where(
                    AgentSubscription.source_task_id == source.id,
                    col(AgentSubscription.topic).in_(topics),
                )
            )
        )
    for target in recipients:
        await deliver(db, source, message, target, wake=True)
    return message


async def inbox(
    db: AsyncSession,
    task: AgentTask,
    after: int = 0,
    limit: int = 100,
    *,
    assigned: str | None = None,
    include_source_agent: bool = False,
) -> list[dict[str, Any]]:
    if task.cancelled:
        return []
    query = (
        select(AgentMessage)
        .join(AgentDelivery)
        .where(
            AgentDelivery.org_id == task.org_id,
            AgentDelivery.workspace_id == task.workspace_id,
            AgentDelivery.recipient_task_id == task.id,
            AgentMessage.org_id == task.org_id,
            AgentMessage.workspace_id == task.workspace_id,
            AgentMessage.sequence > after,
        )
        .order_by(col(AgentMessage.sequence))
        .execution_options(yield_per=limit)
    )
    if assigned:
        query = query.where(AgentDelivery.checkpoint_attempt_id == assigned)
    rows = await db.stream_scalars(query)
    result = []
    try:
        async for msg in rows:
            if msg.expires_at and msg.expires_at <= datetime.now(UTC):
                continue
            source = await visible(db, task, msg.source_task_id, revision=msg.source_revision)
            if not source:
                continue
            result.append(
                {
                    "message_id": msg.id,
                    "kind": msg.kind,
                    "content": msg.content,
                    "source_task_id": msg.source_task_id,
                    "sequence": str(msg.sequence),
                    "topic": msg.topic,
                    "request_id": msg.request_id,
                }
            )
            if msg.client_message_id == f"result:{source.id}":
                result[-1]["result_ref"] = json.loads(msg.content)["result_ref"]
                if include_source_agent:
                    result[-1]["source_agent_id"] = source.agent_id
            if len(result) >= limit:
                break
    finally:
        await rows.close()
    return result


async def links(db: AsyncSession, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project delivery metadata only when both endpoints are visible."""
    from sqlalchemy import or_

    from cubeplex.utils.time import utc_isoformat

    active = [t["task_id"] for t in tasks if t["status"] != "cancelled"]
    if not active:
        return []
    subscriptions = await db.scalars(
        select(AgentSubscription)
        .where(
            col(AgentSubscription.source_task_id).in_(active),
            col(AgentSubscription.recipient_task_id).in_(active),
        )
        .order_by(col(AgentSubscription.id))
    )
    edges: list[dict[str, Any]] = [
        {
            "source_task_id": row.source_task_id,
            "recipient_task_id": row.recipient_task_id,
            "kind": "subscribe",
            "topic": row.topic,
            "created_at": utc_isoformat(row.created_at),
            "id": row.id,
        }
        for row in subscriptions
    ]
    messages = await db.execute(
        select(AgentMessage, AgentDelivery)
        .join(AgentDelivery, col(AgentDelivery.message_id) == col(AgentMessage.id))
        .join(AgentTask, col(AgentMessage.source_task_id) == col(AgentTask.id))
        .where(
            col(AgentMessage.source_task_id).in_(active),
            col(AgentDelivery.recipient_task_id).in_(active),
            AgentMessage.source_revision == AgentTask.goal_revision,
            or_(
                col(AgentMessage.expires_at).is_(None),
                col(AgentMessage.expires_at) > datetime.now(UTC),
            ),
        )
        .order_by(col(AgentMessage.sequence).desc(), col(AgentDelivery.id))
        .limit(100)
    )
    attempts = {task["task_id"]: task["attempt_id"] for task in tasks}
    for msg, delivery in messages:
        producer = attempts[msg.source_task_id]
        edges.append(
            {
                "source_task_id": msg.source_task_id,
                "recipient_task_id": delivery.recipient_task_id,
                "kind": msg.kind,
                "topic": msg.topic,
                "created_at": utc_isoformat(msg.created_at),
                "id": delivery.id,
                "message_id": msg.id,
                "sequence": str(msg.sequence),
                "result_attempt_id": (
                    producer if msg.client_message_id == f"result:{producer}" else None
                ),
            }
        )
    return edges
