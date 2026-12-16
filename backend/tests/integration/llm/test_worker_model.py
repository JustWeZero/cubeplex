"""Exercise the worker's saved model chain down to HTTPX, without a database."""

import json
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from cubeloop.errors import ProviderError
from cubeloop.providers.base import TextContent, UserMessage

from cubeplex.config import config
from cubeplex.llm.builder import build_chain_model
from cubeplex.llm.config import ModelConfig, ProviderConfig
from cubeplex.llm.snapshot import LLMSnapshot, ModelPreset
from cubeplex.workers.model import WorkerModelError, build_worker_model

PRIMARY = "http://127.0.0.1:18081/v1"
BACKUP = "http://127.0.0.1:18082/v1"


def _models(backup: str = BACKUP) -> tuple[LLMSnapshot, ModelPreset]:
    preset = ModelPreset("local", "first/chat", ("second/chat",), "custom", True)
    providers = {
        slug: ProviderConfig(
            base_url=url,
            api_key="private",
            models=[ModelConfig(id="chat", name="chat", context_window=8192, max_tokens=2048)],
        )
        for slug, url in (("first", PRIMARY), ("second", backup))
    }
    return LLMSnapshot(providers, (preset,), {}), preset


@pytest.mark.parametrize("backup", ["", BACKUP + "0", BACKUP + "/extra", BACKUP + "?key=x"])
async def test_reject_implicit_or_unlisted_backup_before_inference(
    monkeypatch: pytest.MonkeyPatch, backup: str
) -> None:
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [PRIMARY, BACKUP])
    async with AsyncExitStack() as stack, respx.mock as wire:
        with pytest.raises(WorkerModelError):
            build_worker_model(*_models(backup), stack=stack)
        assert not wire.calls


@pytest.mark.parametrize("file", ["missing.pem", "invalid.pem", "", False])
async def test_bad_private_ca_blocks_the_whole_chain_without_disclosing_its_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, file: str | bool
) -> None:
    (tmp_path / "invalid.pem").write_text("not a certificate")
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [PRIMARY, BACKUP])
    ca_file = str(tmp_path / file) if isinstance(file, str) and file else file
    monkeypatch.setitem(config.multi_agent, "ca_file", ca_file)
    async with AsyncExitStack() as stack:
        with pytest.raises(WorkerModelError, match="multi_agent.ca_file") as failure:
            build_worker_model(*_models(), stack=stack)
        assert str(tmp_path) not in str(failure.value)


@pytest.mark.parametrize("offline", [False, True])
async def test_worker_read_timeout_preserves_fallback_and_single_agent_defaults(
    monkeypatch: pytest.MonkeyPatch, offline: bool
) -> None:
    monkeypatch.setitem(config.multi_agent, "model_read_timeout_seconds", 675)
    monkeypatch.setitem(
        config.multi_agent, "allowed_model_base_urls", [PRIMARY + "/", BACKUP] if offline else None
    )
    messages = [UserMessage(content=[TextContent(text="test")])]
    snap, preset = _models()
    chunk = {
        "id": "one",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "chat",
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
    }
    async with respx.mock as wire, AsyncExitStack() as stack:
        route = wire.post(PRIMARY + "/chat/completions").respond(
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )
        worker = build_worker_model(snap, preset, stack=stack)
        single = build_chain_model(snap, preset)
        for model in single.chain:
            stack.push_async_callback(model.provider._client.close)
        for model in (worker, single):
            response = await model.generate(messages=messages)
            assert response.content[0].text == "ok"
        assert [r.request.extensions["timeout"]["read"] for r in route.calls] == [675, 600]
        assert all(r.request.headers["Authorization"] == "Bearer private" for r in route.calls)
        assert [m.spec.provider_id for m in worker.chain] == ["first", "second"]
    assert all(m.provider._client.is_closed() for m in worker.chain)


async def test_unknown_outcome_never_replays_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [PRIMARY, BACKUP])
    async with respx.mock as wire, AsyncExitStack() as stack:
        wire.post(PRIMARY + "/chat/completions").mock(side_effect=httpx.ReadTimeout)
        wire.post(BACKUP + "/chat/completions").mock(side_effect=httpx.ReadTimeout)
        worker = build_worker_model(*_models(), stack=stack)
        with pytest.raises(ProviderError):
            await worker.generate(messages=[UserMessage(content=[TextContent(text="test")])])
        assert len(wire.calls) == 1


async def _generate(
    monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], *, responses: bool = True
) -> Any:
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [PRIMARY, BACKUP])
    snap, preset = _models()
    path = "/chat/completions"
    if responses:
        snap.providers["first"].api = "openai-responses"
        path = "/responses"
    async with respx.mock as wire, AsyncExitStack() as stack:
        wire.post(PRIMARY + path).respond(
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )
        worker = build_worker_model(snap, preset, stack=stack)
        try:
            return await worker.generate(messages=[UserMessage(content=[TextContent(text="go")])])
        finally:
            assert len(wire.calls) == 1


def _response_events(item: dict[str, Any]) -> list[dict[str, Any]]:
    initial = dict(item, status="in_progress")
    text = item["type"] == "message"
    initial.update({"content": []} if text else {"arguments": ""})
    events = [
        {
            "type": "response.created",
            "response": {"id": "r", "status": "in_progress", "output": []},
        },
        {"type": "response.output_item.added", "output_index": 0, "item": initial},
        {
            "type": "response.output_text.delta"
            if text
            else "response.function_call_arguments.delta",
            "item_id": item["id"],
            "output_index": 0,
            "delta": item["content"][0]["text"] if text else item["arguments"],
        },
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {
            "type": "response.completed",
            "response": {"id": "r", "status": "completed", "output": [item]},
        },
    ]
    return [dict(event, sequence_number=i) for i, event in enumerate(events)]


@pytest.mark.parametrize(
    "outcome",
    [
        "valid",
        "eof",
        "incomplete",
        "wrong_status",
        "different_response",
        "missing_item",
        "changed_text",
    ],
)
async def test_responses_needs_a_matching_terminal(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    events = _response_events(
        {
            "id": "msg",
            "role": "assistant",
            "type": "message",
            "status": "completed",
            "content": [{"type": "output_text", "text": "answer", "annotations": []}],
        }
    )
    if outcome == "valid":
        assert (await _generate(monkeypatch, events)).content[0].text == "answer"
        return
    if outcome == "eof":
        events.pop()
    elif outcome == "incomplete":
        events[-1]["type"] = "response.incomplete"
        events[-1]["response"]["status"] = "incomplete"
    elif outcome == "wrong_status":
        events[-1]["response"]["status"] = "in_progress"
    elif outcome == "different_response":
        events[-1]["response"]["id"] = "foreign"
    elif outcome == "changed_text":
        events[2]["delta"] = "foreign"
    elif outcome == "missing_item":
        events.pop(-2)
    with pytest.raises(ProviderError):
        await _generate(monkeypatch, events)


@pytest.mark.parametrize(
    "outcome",
    [
        "valid",
        "broken_json",
        "foreign_delta",
        "call_changed",
        "name_changed",
        "args_changed",
        "wrong_done",
    ],
)
async def test_responses_tool_matches_one_complete_call(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    item = {
        "id": "fn",
        "type": "function_call",
        "call_id": "call",
        "name": "delegate",
        "status": "completed",
        "arguments": '{"target":"analyst"}',
    }
    if outcome == "broken_json":
        item["arguments"] = '{"target":"analyst"'
    events = _response_events(item)
    if outcome == "valid":
        result = await _generate(monkeypatch, events)
        assert result.content[0].id == "call|fn"
        assert result.content[0].arguments == {"target": "analyst"}
        return
    if outcome == "foreign_delta":
        events[2]["item_id"] = "foreign"
    elif outcome == "call_changed":
        events[1]["item"]["call_id"] = "foreign"
    elif outcome == "name_changed":
        events[1]["item"]["name"] = "different"
    elif outcome == "wrong_done":
        events.insert(
            3,
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "fn",
                "arguments": item["arguments"],
                "name": "foreign",
            },
        )
    elif outcome == "args_changed":
        events[-1]["response"]["output"] = [dict(item, arguments="{}")]
    with pytest.raises(ProviderError):
        await _generate(monkeypatch, events)


@pytest.mark.parametrize("outcome", ["changed_id", "changed_index", "multiple_choices"])
async def test_chat_does_not_merge_unrelated_completions(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    events = [
        {
            "id": "first",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "chat",
            "choices": [{"index": 0, "delta": {"content": "text"}, "finish_reason": finish}],
        }
        for finish in (None, "stop")
    ]
    if outcome == "changed_id":
        events[-1]["id"] = "second"
    elif outcome == "changed_index":
        events[-1]["choices"][0]["index"] = 1
    else:
        events[-1]["choices"].append(dict(events[-1]["choices"][0], index=1))
    with pytest.raises(ProviderError):
        await _generate(monkeypatch, events, responses=False)
