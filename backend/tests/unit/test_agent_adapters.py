import json

import httpx
import pytest

from cubeplex.services.agent_adapters import a2a, dify, hermes, probe
from cubeplex.services.agent_adapters.wire import Rejected, Run


@pytest.mark.parametrize(
    ("kind", "path", "card"),
    [
        ("workflow", "/info", {"mode": "workflow"}),
        ("chatflow", "/info", {"mode": "advanced-chat"}),
        ("agent", "/info", {"mode": "agent"}),
        (
            "hermes",
            "/v1/capabilities",
            {
                "auth": {"type": "bearer", "required": True},
                "features": {"run_submission": True, "run_status": True},
                "endpoints": {
                    "runs": {"method": "POST", "path": "/v1/runs"},
                    "run_status": {"method": "GET", "path": "/v1/runs/{run_id}"},
                },
            },
        ),
        (
            "a2a",
            "/.well-known/agent-card.json",
            {
                "supportedInterfaces": [
                    {
                        "url": "https://service",
                        "protocolBinding": "HTTP+JSON",
                        "protocolVersion": "1.0",
                    }
                ]
            },
        ),
    ],
)
async def test_read_only_discovery(kind: str, path: str, card: dict[str, object]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == path and not request.content
        return httpx.Response(200, json=card)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, kind)
        if kind == "hermes":
            card["profile"] = "remote"
            run = Run("test", "op")
            run.profile = "different"
            assert not await probe(client, kind, run)
            run.profile = "remote"
            assert await probe(client, kind, run)
        card.clear()
        assert not await probe(client, kind)


async def test_chat_end_required_before_publishing_text() -> None:
    run = Run("question", "public-id", "old")
    data = 'data: {"event":"message","task_id":"task","answer":"hello"}\n\n'

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat-messages"
        assert json.loads(request.content) == {
            "query": "question",
            "inputs": {},
            "response_mode": "streaming",
            "user": "public-id",
            "conversation_id": "old",
        }
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ValueError):
            await dify.execute(client, "chatflow", run)
        assert run.remote_id == "task"
        data += 'data: {"event":"message_end","conversation_id":"old"}\n\n'
        assert await dify.execute(client, "agent", run) == "hello"
        assert run.session == "old"


async def test_hermes_independent_run_and_status() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/v1/runs"
            assert json.loads(request.content) == {"input": "go", "session_id": "session"}
            return httpx.Response(202, json={"run_id": "run-1"})
        assert request.url.path == "/v1/runs/run-1"
        return httpx.Response(
            200,
            json={
                "run_id": "run-1",
                "session_id": "session",
                "status": "completed",
                "output": "done",
            },
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await hermes.execute(client, Run("go", "op", "session")) == "done"


async def test_a2a_refusal_with_explicit_inline_attachment() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/message:send"
        assert json.loads(request.content)["message"]["parts"] == [
            {"text": "go"},
            {"raw": "YWJj", "mediaType": "text/plain"},
        ]
        return httpx.Response(
            200, json={"task": {"id": "t1", "status": {"state": "TASK_STATE_REJECTED"}}}
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(Rejected):
            await a2a.execute(client, Run("go", "op", attachment=b"abc"))


async def test_stop_acknowledgement_does_not_confirm_cancellation() -> None:
    from cubeplex.services.agent_adapters import cancel

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/v1/runs/r42"
            return httpx.Response(
                200, json={"run_id": "r42", "session_id": "op", "status": "completed"}
            )
        assert request.url.path == "/v1/runs/r42/stop"
        return httpx.Response(200, json={"run_id": "r42", "status": "stopping"})

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert not await cancel(client, "hermes", Run("", "op", remote_id="r42"))


async def test_workflow_uses_only_bound_input_and_preserves_unknown_outputs() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/workflows/run"
        assert json.loads(request.content) == {
            "user": "public",
            "response_mode": "streaming",
            "inputs": {"question": "hello"},
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"event":"workflow_finished","task_id":"task","data":'
                '{"status":"succeeded","outputs":{"custom":[1,2]}}}\n\n'
            ),
        )

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        answer = await dify.execute(
            client, "workflow", Run("hello", "public", validated={"question": "hello"})
        )
        assert json.loads(answer) == {"custom": [1, 2]}


async def test_discovery_rejects_redirects_and_foreign_interfaces() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "service"
        if request.url.path == "/info":
            return httpx.Response(307, headers={"location": "https://other/info"})
        return httpx.Response(
            200,
            json={
                "supportedInterfaces": [
                    {
                        "url": "https://other",
                        "protocolBinding": "HTTP+JSON",
                        "protocolVersion": "1.0",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await probe(client, "workflow")
        assert not await probe(client, "a2a")
