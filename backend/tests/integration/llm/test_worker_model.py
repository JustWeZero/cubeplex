"""Exercise the worker's saved model chain down to HTTPX, without a database."""

import json
from contextlib import AsyncExitStack
from pathlib import Path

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
