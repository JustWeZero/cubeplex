"""Append visible state changes in the transaction that owns the business write."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from cubeplex.models.conversation import Conversation
from cubeplex.models.conversation_event import ConversationEvent


async def append_event(
    db: AsyncSession,
    conversation_id: str,
    *,
    event_type: str,
    data: dict[str, Any],
    session_id: str | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    task_id: str | None = None,
    instance_id: str | None = None,
    event_id: str | None = None,
    actor_user_id: str | None = None,
) -> int:
    """Call just before commit. The row lock prevents a later cursor committing first."""
    await db.flush()
    stmt = (
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    conversation = (await db.execute(stmt)).scalar_one()
    if event_id:
        existing = await db.get(ConversationEvent, event_id)
        if existing:
            if existing.conversation_id != conversation_id:
                raise ValueError("Event belongs to a different conversation")
            return existing.durable_seq

    conversation.event_cursor += 1
    db.add(
        ConversationEvent(
            id=event_id or "",
            org_id=conversation.org_id,
            workspace_id=conversation.workspace_id,
            conversation_id=conversation_id,
            durable_seq=conversation.event_cursor,
            event_type=event_type,
            data=data,
            session_id=session_id,
            run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            instance_id=instance_id,
            actor_user_id=actor_user_id,
        )
    )
    await db.flush()
    return conversation.event_cursor
