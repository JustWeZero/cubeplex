"""Runs API contracts exercised against the Hermes Agent v1.0.4 gateway."""

import json
from typing import Any

import httpx
import pytest

from cubeplex.services.agent_adapters import cancel, hermes, probe
from cubeplex.services.agent_adapters.wire import Run


def capabilities() -> dict[str, Any]:
    return {
        "auth": {"type": "bearer", "required": True},
        "features": {
            "run_submission": True,
            "session_continuity_header": "X-Hermes-Session-Id",
            "run_status": True,
            "run_stop": True,
            "run_events_sse": True,
            "runs_idempotency": {"supported": True, "durable": True, "retention_seconds": 86400},
        },
        "endpoints": {
            "runs": {"method": "POST", "path": "/v1/runs"},
            "run_status": {"method": "GET", "path": "/v1/runs/{run_id}"},
            "run_events": {"method": "GET", "path": "/v1/runs/{run_id}/events"},
            "run_stop": {"method": "POST", "path": "/v1/runs/{run_id}/stop"},
        },
    }


async def test_probe_rejects_anonymous_or_unqueryable_gateway_and_attachments() -> None:
    info = capabilities()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v1/capabilities"
        return httpx.Response(200, json=info)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "hermes")
        info["auth"]["required"] = False
        assert not await probe(client, "hermes")
        info = capabilities()
        info["features"]["run_status"] = False
        assert not await probe(client, "hermes")
        info = capabilities()
        assert not await probe(client, "hermes", attachment=True)


async def test_completion_cannot_rebind_the_next_turn_to_a_foreign_session() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "run_1", "status": "started"})
        return httpx.Response(
            200,
            json={
                "run_id": "run_1",
                "session_id": "foreign",
                "status": "completed",
                "output": "private",
            },
        )

    run = Run("follow up", "op_2", session="op_1")
    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ValueError):
            await hermes.execute(client, run)
    assert run.session == "op_1"


async def test_cancel_checks_the_same_run_after_a_stop_acknowledgment() -> None:
    statuses = iter(["running", "cancelled"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == "/v1/runs/run_1/stop"
            return httpx.Response(200, json={"run_id": "run_1", "status": "stopping"})
        assert request.url.path == "/v1/runs/run_1"
        return httpx.Response(
            200, json={"run_id": "run_1", "session_id": "op_1", "status": next(statuses)}
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await cancel(client, "hermes", Run("", "op_1", remote_id="run_1"))


async def test_timeout_after_submission_keeps_the_operation_key_without_reposting() -> None:
    submitted: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=capabilities())
        assert json.loads(request.content) == {"input": "follow up", "session_id": "op_1"}
        submitted.append(request.headers.get("Idempotency-Key"))
        raise httpx.ReadTimeout("Lost the response")

    run = Run("follow up", "op_2", session="op_1")
    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "hermes", run)
        with pytest.raises(httpx.ReadTimeout):
            await hermes.execute(client, run)
    assert submitted == ["op_2"]


@pytest.mark.parametrize("lost_stream", [False, True])
async def test_stream_reconciles_by_run_id_without_publishing_deltas(lost_stream: bool) -> None:
    run = Run("hello", "op_1")
    submitted = False
    streamed = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal submitted, streamed
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json=capabilities())
        if request.method == "POST":
            assert request.url.path == "/v1/runs" and not submitted
            submitted = True
            return httpx.Response(202, json={"run_id": "run_1", "status": "started"})
        if request.url.path == "/v1/runs/run_1/events":
            streamed = True
            if lost_stream:
                raise httpx.ReadTimeout("No event arrived")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=(
                    ": open\n\n"
                    'id: 0\ndata: {"run_id":"run_1","event":"message.delta","delta":"draft"}\n\n'
                    'id: 1\ndata: {"run_id":"run_1","event":"run.completed","output":"done"}\n\n'
                ),
            )
        assert streamed and request.url.path == "/v1/runs/run_1"
        return httpx.Response(
            200,
            json={
                "run_id": "run_1",
                "session_id": "op_1",
                "status": "completed",
                "output": "done",
            },
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "hermes", run)
        assert await hermes.execute(client, run) == "done"
    assert run.session == "op_1" and run.remote_id == "run_1"


@pytest.mark.parametrize("surface", ["stream", "status"])
async def test_unconsumed_steer_cannot_be_reported_as_delivered(surface: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json=capabilities())
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "run_1"})
        terminal = {"run_id": "run_1", "output": "old answer"}
        if request.url.path.endswith("/events"):
            terminal["event"] = "run.completed"
            if surface == "stream":
                terminal["pending_steer"] = "revise"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(terminal)}\n\n",
            )
        if surface == "status":
            terminal["pending_steer"] = "revise"
        return httpx.Response(200, json={**terminal, "status": "completed", "session_id": "op_1"})

    run = Run("go", "op_1")
    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "hermes", run)
        with pytest.raises(ValueError):
            await hermes.execute(client, run)


async def test_undeclared_continuity_starts_fresh_without_sending_previous_session() -> None:
    info = capabilities()
    info["features"].pop("session_continuity_header", None)
    run = Run("new request", "op_2", session="op_1")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json=info)
        if request.method == "POST":
            assert json.loads(request.content) == {"input": "new request", "session_id": "op_2"}
            return httpx.Response(202, json={"run_id": "run_2"})
        return httpx.Response(
            200,
            json={"run_id": "run_2", "session_id": "op_2", "status": "completed", "output": "ok"},
        )

    info["features"]["run_events_sse"] = False
    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "hermes", run)
        assert await hermes.execute(client, run) == "ok"
