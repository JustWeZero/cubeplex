"""A summary may change the model view, never the instance transcript."""

from typing import Any

import httpx
import pytest
from cubeloop.agent.types import AgentContext
from cubeloop.providers.base import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from cubeloop.providers.faux import FauxProvider, faux_assistant_message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.agents.actions.capabilities.conversation_history import InstancePage, instance_page
from cubeplex.agents.checkpointer import shared_checkpointer
from cubeplex.config import config
from cubeplex.models import ConversationExecutionAdmission, ExecutionAttempt, Membership
from cubeplex.workers.context import InstanceCompaction, prepare_context, stage_summary
from tests.e2e.conftest import create_worker_conversation


async def test_incremental_context(
    member_client: tuple[httpx.AsyncClient, str],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, ws = member_client
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}/conversations"
    cid = (await create_worker_conversation(client, base)).json()["id"]
    root = (
        await client.post(
            f"{base}/{cid}/messages", json={"client_message_id": cid, "content": "report"}
        )
    ).json()
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, root["attempt_id"])
        assert attempt
        admission = await db.get(ConversationExecutionAdmission, attempt.admission_id)
        assert admission
        actor = admission.actor_user_id
        attempt.status = "completed"
        tid = attempt.session_id
    monkeypatch.setitem(config.compaction, "keep_tail_tokens", 128)
    history: list[Message] = []
    for n in range(8):
        history.extend(
            [
                UserMessage(content=[TextContent(text=f"turn {n}")], timestamp=float(n)),
                faux_assistant_message("history " * 100),
            ]
        )
    history[1:1] = [
        AssistantMessage(
            content=[
                ToolCall(
                    id="read", name="read_task_result", arguments={"result_ref": "private-ref"}
                )
            ]
        ),
        ToolResultMessage(
            tool_call_id="read",
            tool_name="read_task_result",
            content=[TextContent(text="private-result")],
        ),
    ]
    summaries: list[str] = []

    def summarize(messages: Any, *args: Any) -> Any:
        summaries.append(str(messages))
        return faux_assistant_message("summary")

    async with shared_checkpointer() as cp:
        await cp.append(tid, history)

        async def append_during_summary(messages: Any, *args: Any) -> Any:
            await cp.append(tid, [UserMessage(content=[TextContent(text="new")], timestamp=9.0)])
            return summarize(messages)

        provider = FauxProvider(provider_id="test-summary")
        monkeypatch.setattr("cubeplex.llm.builder.build_provider", lambda *a, **kw: provider)
        provider.set_responses([summarize])
        auto = InstanceCompaction(provider.model("test"), 512)
        context = AgentContext(system_prompt="stable role", messages=history)
        await auto.transform_context(history, ctx=context)
        assert context.extra.get("compaction_until_msg_index")
        provider.set_responses([faux_assistant_message("", stop_reason="error")])
        await stage_summary(attempt.id)
        await prepare_context(cp, attempt, actor, resume=False)
        first = await cp.load(tid)
        assert first and not (first.extra or {}).get("compaction_until_msg_index")
        provider.set_responses([append_during_summary])
        await stage_summary(attempt.id)
        await prepare_context(cp, attempt, actor, resume=False)
        fresh = await cp.load(tid)
        assert fresh and fresh.extra and fresh.extra["summary_revision"] == 1
        assert len(summaries) == 2 and all("turn 0" in body for body in summaries)
        assert "private-result" not in str(summaries) and "private-ref" not in str(summaries)
        assert len(fresh.messages) == len(history) + 1
        ctx = AgentContext(
            system_prompt="stable role", messages=list(fresh.messages), extra=fresh.extra
        )
        middleware = InstanceCompaction(provider.model("test"), 128000)
        view = await middleware.transform_context(ctx.messages, ctx=ctx)
        follow_up = await middleware.transform_context(
            [*ctx.messages, UserMessage(content=[TextContent(text="again")], timestamp=10.0)],
            ctx=ctx,
        )
        assert ctx.system_prompt == "stable role"
        assert len(view) < len(history)
        assert "summary" in str(view[0].content)
        assert [m.content for m in view] == [m.content for m in follow_up[:-1]]
        async with session_factory.begin() as db:
            latest = await instance_page(db, attempt, actor, InstancePage(limit=1))
            assert latest["messages"][0]["content"][0]["text"] == "new"
            earlier = await instance_page(
                db,
                attempt,
                actor,
                InstancePage(before_seq=latest["next_before_seq"], limit=len(history)),
            )
            assert earlier["messages"][0]["content"][0]["text"] == "turn 0"
            membership = await db.get(Membership, (actor, ws))
            assert membership
            await db.delete(membership)
            await db.flush()
            with pytest.raises(PermissionError):
                await instance_page(db, attempt, actor, InstancePage())
