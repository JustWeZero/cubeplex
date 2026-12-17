"""Paginated read access to a cubeloop conversation's checkpoint history.

cubeloop's ``PostgresCheckpointer.load()`` returns the entire history with no
LIMIT — for long conversations the wire payload, msgpack/Pydantic decode,
and JSON re-serialization are the dominant bootstrap cost.

This helper queries ``cubepi_messages`` directly through cubeplex's existing
SQLAlchemy pool (no extra asyncpg pool), pages by ``seq``, and skips the
Pydantic round-trip — the stored payload is already
``Message.model_dump(mode="json")`` shape, so we can hand it to the frontend
verbatim after metadata patching and deferred-tool unwrapping.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import msgpack
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.agents.stream import unwrap_deferred_in_message_dicts


def _is_internal_background_input(message: dict[str, Any]) -> bool:
    if message.get("role") != "user":
        return False
    metadata = message.get("metadata")
    if not isinstance(metadata, dict):
        return False
    if metadata.get("source") == "background_task":
        return True
    notice_id = metadata.get("notice_id")
    return isinstance(notice_id, str) and notice_id.startswith(("bge-", "scmw-", "scmd-"))


@dataclass(frozen=True)
class HistoryWindow:
    """Result of a paginated history read.

    ``messages`` is in chronological (oldest-first) order so callers can append
    in render order. ``oldest_seq`` is the ``seq`` of the first message in
    the slice (or ``None`` when empty) — pass it back as ``before_seq`` on
    the next call to fetch the older page. ``has_more`` is true iff at
    least one message exists with ``seq < oldest_seq``.
    """

    messages: list[dict[str, Any]]
    oldest_seq: int | None
    has_more: bool


async def load_history_window(
    session: AsyncSession,
    thread_id: str,
    *,
    before_seq: int | None = None,
    limit: int,
    include_background_notices: bool = False,
    visible_run_ids: list[str] | None = None,
    omit_reasoning: bool = False,
) -> HistoryWindow:
    """Load up to ``limit`` messages ending at ``before_seq`` (exclusive).

    ``before_seq=None`` returns the most recent ``limit`` messages, which is
    what conversation bootstrap wants. A subsequent backscroll request passes
    the previous slice's ``oldest_seq`` as ``before_seq``.

    Chat history passes ``include_background_notices`` so a delivered result
    stays in checkpoint order and the client can draw it as a result card.
    Other readers leave the flag off so that internal input is not treated as
    something the user said.
    """
    if limit <= 0:
        return HistoryWindow(messages=[], oldest_seq=None, has_more=False)

    # +1 probe row tells us whether older messages exist without a COUNT(*)
    params: dict[str, Any] = {"tid": thread_id, "limit": limit + 1}
    sql = "SELECT seq, role, metadata, payload FROM cubepi_messages WHERE thread_id = :tid"
    if visible_run_ids is not None:
        # Each instance has its own checkpoint sequence. Merge only the actor's
        # admitted runs, keeping a conversation-wide cursor for backscroll.
        sql = """
            SELECT seq,role,metadata,payload,answer,gaps FROM (
                SELECT row_number() OVER (ORDER BY m.created_at,m.thread_id,m.seq) AS seq,
                       m.role,m.metadata,m.payload,
                       CASE WHEN m.role='assistant' AND a.intent->'delivery' IS NOT NULL
                            THEN coalesce(t.result,'') END AS answer,
                       a.intent->'delivery'->'unmet_requirements' AS gaps
                FROM execution_attempts a
                JOIN cubepi_messages m ON m.thread_id=a.session_id AND m.run_id=a.run_id
                LEFT JOIN agent_tasks t ON t.id=a.task_id
                WHERE a.conversation_id=:tid AND a.run_id=ANY(CAST(:runs AS text[]))
                  AND (a.intent->>'autonomous' IS DISTINCT FROM 'true'
                    OR (a.agent_id='supervisor' AND (
                        (m.role='user' AND a.intent->>'receipt' IS NULL)
                        OR (m.role='assistant' AND t.attempt_id=a.id
                            AND (a.intent->'delivery' IS NOT NULL
                                OR (t.result_ref IS NOT NULL AND a.status='completed'))
                            AND m.seq=(SELECT max(last.seq) FROM cubepi_messages last
                                WHERE last.thread_id=m.thread_id AND last.run_id=m.run_id
                                AND last.role='assistant'))
                    )))
                  AND (m.role <> 'user' OR a.intent->>'inbox_for' IS NULL)
            ) visible WHERE TRUE
        """
        params["runs"] = visible_run_ids
    if before_seq is not None:
        sql += " AND seq < :before"
        params["before"] = before_seq
    sql += " ORDER BY seq DESC LIMIT :limit"

    rows = (await session.execute(text(sql), params)).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    decoded: list[dict[str, Any]] = []
    for row in reversed(rows):  # DB returned newest-first; flip to chronological
        seq, _role, raw_meta, payload = row[:4]
        data = msgpack.unpackb(bytes(payload), raw=False)
        if visible_run_ids is not None and row.answer is not None:
            answer = row.answer
            if row.gaps:
                answer += "\n\nMissing: " + ", ".join(row.gaps)
            data["content"] = [
                {"type": "text", "text": answer.strip() if not row.answer else answer}
            ]
        # Filter the public copy only. The provider may need thinking blocks on replay.
        if (visible_run_ids is not None or omit_reasoning) and _role == "assistant":
            content = data.get("content")
            if isinstance(content, list):
                data["content"] = [
                    block for block in content if block.get("type") in {"text", "tool_call"}
                ]
            for private in ("thinking", "reasoning", "reasoning_content"):
                data.pop(private, None)
        if isinstance(raw_meta, str):
            data["metadata"] = json.loads(raw_meta)
        elif raw_meta is not None:
            data["metadata"] = raw_meta
        else:
            data["metadata"] = {}
        # seq is the stable per-message cursor the frontend uses for the
        # ``#msg-<seq>`` anchor (search deep-links rely on this), and the
        # caller uses ``oldest_seq`` to drive backscroll pagination.
        data["seq"] = int(seq)
        decoded.append(data)

    messages = unwrap_deferred_in_message_dicts(decoded)
    if not include_background_notices:
        messages = [message for message in messages if not _is_internal_background_input(message)]
    oldest_seq = int(rows[-1][0]) if rows else None
    return HistoryWindow(messages=messages, oldest_seq=oldest_seq, has_more=has_more)


# Walk this many recent assistant messages when looking up todo state. Agents
# typically rewrite the todo list every few turns; the bound caps decode work
# on long conversations and matches the practical depth where todos go stale.
_TODOS_LOOKBACK_ASSISTANTS = 100


def latest_write_todos(content: object) -> list[dict[str, Any]] | None:
    """Return the last valid ``write_todos`` list in one assistant message.

    ``None`` means this message has no valid call. An empty list is a valid
    call that clears the plan. A malformed call is skipped, so an earlier
    valid call in the same message is kept.
    """
    if not isinstance(content, list):
        return None
    found: list[dict[str, Any]] | None = None
    for block in content:
        parsed = _parse_write_todos_block(block)
        if parsed is None:
            continue
        found = parsed
    return found


def _parse_write_todos_block(block: object) -> list[dict[str, Any]] | None:
    if not (
        isinstance(block, dict)
        and block.get("type") == "tool_call"
        and block.get("name") == "write_todos"
    ):
        return None
    args = block.get("arguments")
    raw_todos = args.get("todos") if isinstance(args, dict) else None
    if not isinstance(raw_todos, list):
        # Mid-stream truncation or a schema drift. Skip this call.
        return None
    out: list[dict[str, Any]] = []
    for item in raw_todos:
        if not isinstance(item, dict):
            continue
        description = item.get("content")
        if not isinstance(description, str) or not description.strip():
            continue
        status = item.get("status")
        if status not in ("in_progress", "blocked", "completed"):
            status = "pending"
        out.append({"id": None, "description": description.strip(), "status": status})
    return out


async def find_latest_todos(
    session: AsyncSession,
    thread_id: str,
    *,
    limit: int = _TODOS_LOOKBACK_ASSISTANTS,
) -> list[dict[str, Any]] | None:
    """Return the parsed todo list from the most recent ``write_todos`` call.

    The conversation bootstrap returns only a tail of the history, so a
    naive client-side walk over the tail can miss a still-current todo
    list whose ``write_todos`` call lives further back. We scan the
    newest ``limit`` assistant rows directly. Within a row, the last valid
    call wins. ``None`` means no todos were ever written (or none within
    the bound).
    """
    sql = (
        "SELECT payload FROM cubepi_messages "
        "WHERE thread_id = :tid AND role = 'assistant' "
        "ORDER BY seq DESC LIMIT :limit"
    )
    rows = (await session.execute(text(sql), {"tid": thread_id, "limit": limit})).all()
    for (payload,) in rows:
        msg = msgpack.unpackb(bytes(payload), raw=False)
        if not isinstance(msg, dict):
            continue
        parsed = latest_write_todos(msg.get("content"))
        if parsed is None:
            continue
        return parsed
    return None
