"""Stage incremental summaries off the execution path and apply only on a new turn."""

import asyncio
import time
from contextlib import AsyncExitStack
from functools import partial
from typing import TYPE_CHECKING, Any

from cubeloop.agent.types import AgentContext
from cubeloop.checkpointer.postgres import PostgresCheckpointer
from cubeloop.middleware.compaction import CompactionMiddleware
from cubeloop.providers.base import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCall,
    ToolResultMessage,
)
from loguru import logger

from cubeplex.agents.actions.capabilities.conversation_history import authorized_instance
from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.db.engine import async_session_maker
from cubeplex.middleware.compaction import preserve_tool_result_for_compaction
from cubeplex.models import ConversationExecutionAdmission, ExecutionAttempt
from cubeplex.services.conversation_compact import (
    _compact_with_model,
    _load_state,
    activate_summary,
    summary_candidate,
)
from cubeplex.utils.tokens import approx_tokens_of
from cubeplex.workers.model import build_worker_model, load_snapshot_and_release

if TYPE_CHECKING:
    from cubeplex.workers.step import LeasedCheckpointer


_LIVE_TOOLS = {"list_agents", "delegate_task", "read_task_inbox", "read_task_result"}


def replay_message(message: Message) -> Message:
    """Keep call IDs paired, but omit the arguments and evidence from durable history."""
    if isinstance(message, ToolResultMessage) and message.tool_name in _LIVE_TOOLS:
        return message.model_copy(
            update={
                "content": [TextContent(text="Evidence omitted. Recheck access to read.")],
                "details": None,
            }
        )
    if isinstance(message, AssistantMessage) and any(
        isinstance(part, ToolCall) and part.name in _LIVE_TOOLS for part in message.content
    ):
        content = [
            part.model_copy(update={"arguments": {}})
            if isinstance(part, ToolCall) and part.name in _LIVE_TOOLS
            else part
            for part in message.content
        ]
        return message.model_copy(update={"content": content})
    return message


class InstanceCompaction(CompactionMiddleware):
    queue: str | None = None

    def __init__(self, model: Any, window: int) -> None:
        self.started: float | None = None
        self.window = window
        super().__init__(
            summary_model=model,
            max_tokens_before_compact=int(window * 0.7),
            keep_tail_tokens=int(config.get("compaction.keep_tail_tokens", 8000)),
            min_compact_messages=int(config.get("compaction.min_compact_messages", 4)),
            tool_result_compressor=preserve_tool_result_for_compaction,
        )

    async def transform_context(
        self, messages: list[Message], *, ctx: AgentContext, signal: asyncio.Event | None = None
    ) -> list[Message]:
        # The summarizer sees the same projection as the checkpoint. Restore only current
        # observations still present in the uncompacted tail for the executing model.
        history = [replay_message(m) for m in messages]
        live = {
            id(saved): current
            for saved, current in zip(history, messages, strict=True)
            if current is not saved and ctx.run_id and current.run_id == ctx.run_id
        }
        compressed = await super().transform_context(history, ctx=ctx, signal=signal)
        view = [live.get(id(m), m) for m in compressed]
        used = sum(approx_tokens_of(m.model_dump(mode="json")) for m in view)
        ratio = used / self.window
        self.queue = "background" if ratio >= 0.6 else "maintenance" if ratio >= 0.4 else None
        self.started = time.monotonic()
        return view


async def prepare_context(
    cp: "PostgresCheckpointer | LeasedCheckpointer",
    attempt: ExecutionAttempt,
    actor: str,
    *,
    resume: bool,
) -> None:
    async with async_session_maker.begin() as db:
        instance = await authorized_instance(db, attempt, actor)
        if resume or not instance.pending_summary:
            return
        data = await cp.load(instance.id)
        if data:
            merged = activate_summary(
                [replay_message(m) for m in data.messages],
                data.extra or {},
                instance.pending_summary,
            )
            if merged:
                await cp.save_extra(instance.id, merged)
        instance.pending_summary = None


async def stage_summary(attempt_id: str) -> None:
    async with async_session_maker() as db:
        attempt = await db.get(ExecutionAttempt, attempt_id)
        if not attempt or attempt.status != "completed":
            return
        admission = await db.get(ConversationExecutionAdmission, attempt.admission_id)
        if not admission or admission.revoked_at:
            return
        actor = admission.actor_user_id
        await authorized_instance(db, attempt, actor)
    async with shared_checkpointer() as cp:
        data = await cp.load(attempt.session_id)
    if not data or not data.messages:
        return
    history = [replay_message(m) for m in data.messages]
    extra = data.extra or {}
    boundary = extra.get("compaction_until_msg_index", 0)
    if not isinstance(boundary, int) or not 0 <= boundary < len(history):
        return
    async with async_session_maker() as db, AsyncExitStack() as stack:
        result = await _compact_with_model(
            history,
            state=_load_state(extra.get("compaction")),
            boundary=boundary,
            keep_tail_tokens=int(config.get("compaction.keep_tail_tokens", 8000)),
            min_compact_messages=int(config.get("compaction.min_compact_messages", 4)),
            session=db,
            org_id=attempt.org_id,
            encryption_backend=FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            load_snapshot=load_snapshot_and_release,
            build_model=partial(build_worker_model, stack=stack),
        )
    if not result.compacted or not result.state:
        return
    candidate = summary_candidate(history, extra, result.state, result.boundary)
    async with async_session_maker.begin() as db:
        instance = await authorized_instance(db, attempt, actor)
        async with shared_checkpointer() as cp:
            fresh = await cp.load(instance.id)
        if fresh and activate_summary(
            [replay_message(m) for m in fresh.messages], fresh.extra or {}, candidate
        ):
            instance.pending_summary = candidate


async def enqueue_summary(attempt_id: str, queue: str) -> None:
    from cubeplex.workers.celery_app import app

    try:
        await asyncio.to_thread(
            app.send_task,
            "cubeplex.summarize",
            args=[attempt_id],
            queue=queue,
            priority=9 if queue == "maintenance" else 0,
            ignore_result=True,
        )
    except Exception:
        logger.exception("Could not schedule summary for {}", attempt_id)
