"""Actual worker provider requests, not execution deliveries, determine goal usage."""

import json
from contextlib import AsyncExitStack
from dataclasses import replace

import httpx
import pytest
import respx
from cubeloop.providers.base import TextContent, UserMessage

from cubeplex.config import config
from cubeplex.credentials.encryption import FernetBackend
from cubeplex.credentials.keys import parse_vault_keys
from cubeplex.llm.config import ModelCost
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.workers.model import build_worker_model, load_snapshot_and_release
from tests.e2e.test_superagents import Pair, publish
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Sessions


def completion(*, cached: bool = True) -> httpx.Response:
    frame = {
        "id": "same-response",
        "model": "same",
        "created": 1,
        "object": "chat.completion.chunk",
        "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            **({"prompt_tokens_details": {"cached_tokens": 4}} if cached else {}),
        },
    }
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n",
    )


async def test_goal_usage(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    chat_endpoint: str,
) -> None:
    (admin, ws, actor), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    profile = await publish(
        admin, base + "/superagents", {"name": "Test", "model": model, "system_prompt": "hi"}
    )
    body = {"client_message_id": "goal", "content": "hello"}
    url = base + "/conversations"
    create = f"{url}?multi_agent=true&superagent_id={profile['id']}"
    own = url + "/" + (await member.post(create)).json()["id"]
    assert (await member.post(own + "/messages", json=body)).is_success
    summary = (await member.get(own + "/graph")).json()["tasks"][0]["usage"]
    assert set(summary) == {"trial", "elapsed_ms", "delegations"}
    conv = url + "/" + (await admin.post(create)).json()["id"]
    receipt = (await admin.post(conv + "/messages", json=body)).json()
    async with session_factory() as db:
        attempt = await db.get(ExecutionAttempt, receipt["attempt_id"])
        assert attempt
        snap = await load_snapshot_and_release(
            db,
            attempt.org_id,
            FernetBackend(parse_vault_keys(config.get("auth.vault_key"))),
            selected=model,
        )
    preset = snap.model_presets[0]
    price = ModelCost(input=2, output=5, cache_read=0.5)
    choices = snap.providers[model["provider_id"]].models
    choices[0].cost = price
    choices.append(choices[0].model_copy(update={"id": "primary"}))
    messages = [UserMessage(content=[TextContent(text="hi")])]
    async with AsyncExitStack() as stack:
        with respx.mock(assert_all_called=True) as router:
            requests = router.post(chat_endpoint.rstrip("/") + "/chat/completions").mock(
                side_effect=[
                    httpx.Response(429, json={"error": {"message": "busy"}}),
                    httpx.Response(429, json={"error": {"message": "busy"}}),
                    completion(),
                    completion(),
                    completion(cached=False),
                    completion(),
                ]
            )
            chain = build_worker_model(
                snap,
                replace(
                    preset, primary=model["provider_id"] + "/primary", fallbacks=(preset.primary,)
                ),
                stack=stack,
                meter=(attempt, actor, "llm_call"),
            )
            await replace(chain, max_retries_per_model=1).generate(messages)
            price.currency = "EUR"
            compact = build_worker_model(
                snap, preset, stack=stack, meter=(attempt, actor, "compaction")
            )
            await compact.generate(messages)
            await compact.generate(messages)
            price.cache_read = 0
            await compact.generate(messages)
            assert requests.call_count == 6
    assert (await admin.post(conv + "/messages", json=body)).json() == receipt
    usage = (await admin.get(conv + "/graph")).json()["tasks"][0]["usage"]
    assert usage["totals_micro"] == {"USD": 24, "EUR": 24}, usage
    failed, retry, inference, summary, incomplete, unpriced = usage["calls"]
    assert failed["model"] == retry["model"] == "primary"
    assert inference["model"] == "same"
    assert incomplete["cache_read"] is None and incomplete["cost_micro"] is None
    assert unpriced["cache_read"] == 4 and unpriced["cost_micro"] is None
    assert failed["cost_micro"] is None and failed["input"] is None
    assert failed["status"] == "error" and inference["input"] == 6 and inference["cache_read"] == 4
    assert summary["kind"] == "compaction"
    assert len({call["id"] for call in usage["calls"]}) == 6


async def test_external_usage(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cubeplex.workers.step import execute_step
    from tests.e2e.test_superagents import external_task
    from tests.e2e.test_supervisor_delivery import claim

    admin = four_layer_admin_and_member[0]
    _, url, _, root, _ = await external_task((admin, admin), model, monkeypatch, "agent")
    graph = url.removesuffix("/messages") + "/graph"
    assert (await admin[0].get(graph)).json()["tasks"][0]["usage"]["calls"] == []
    with respx.mock as network:
        network.get("https://10.0.0.7/v1/info").respond(json={"mode": "agent"})
        network.get("https://10.0.0.7/v1/parameters").respond(json={"user_input_form": []})
        network.post("https://10.0.0.7/v1/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text='data: {"event":"message","answer":"ok"}\n\n'
            'data: {"event":"message_end","conversation_id":"remote"}\n\n',
        )
        await execute_step(await claim(session_factory, root["attempt_id"]))
    usage = (await admin[0].get(graph)).json()["tasks"][0]["usage"]
    (call,) = usage["calls"]
    assert call["kind"] == "external" and call["status"] == "success"
    assert call["cost_micro"] is None and usage["totals_micro"] == {}
