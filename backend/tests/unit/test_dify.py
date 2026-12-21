import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from cubeplex.services.agent_adapters import cancel, dify, probe
from cubeplex.services.agent_adapters.wire import Rejected, Run


def test_tool_name_cannot_echo_the_application_key() -> None:
    event = dify.tool_update(
        {"id": "r:1", "tool_name": "app-secret", "status": "failed"},
        {},
        "Bearer app-secret",
    )
    assert event is not None and event["name"] is None


async def test_agent_tool_snapshots_only_publish_public_transitions() -> None:
    changes: list[dict[str, Any]] = []

    async def progress(data: dict[str, Any]) -> None:
        if data["event"] == "tool_activity":
            changes.append(data)

    def thought(call: str, status: str) -> dict[str, Any]:
        return {
            "event": "agent_thought",
            # Thought timestamps do not measure tool runtime.
            "created_at": 123 if status == "started" else 125,
            "thought": "private",
            "tool_input": "private",
            "observation": "private",
            "tool_activity": {
                "id": "private:" + call,
                "tool_name": "lookup",
                "status": status,
                "error": "private",
            },
        }

    async with stream(
        thought("a", "started"),
        thought("a", "started"),
        thought("b", "succeeded"),
        thought("a", "failed"),
        thought("a", "running"),
        thought("c", "not_executed"),
        thought("d", "cancelled"),
        thought("e", "private"),
        {"event": "message", "answer": "done"},
        {"event": "message_end"},
    ) as client:
        await dify.execute(client, "agent", Run("q", "op", on_progress=progress))
    common = {"event": "tool_activity", "name": "lookup"}
    assert changes == [
        {**common, "position": 1, "status": "started"},
        {**common, "position": 2, "status": "succeeded"},
        {**common, "position": 1, "status": "failed", "reason": "failed"},
        {**common, "position": 3, "status": "not_executed"},
        {**common, "position": 4, "status": "cancelled"},
    ]


def stream(*events: dict[str, Any]) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        data = "event: ping\r\n\r\n"
        for event in events:
            item = {"task_id": "task", "conversation_id": "session", **event}
            data += f"data: {json.dumps(item)}\r\n\r\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)

    return httpx.AsyncClient(base_url="https://service/v1", transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("end", ["message_end", "error", "disconnect", "empty", "incomplete"])
async def test_agent_stream_replaces_visible_text_before_end(end: str) -> None:
    updates: list[tuple[str, bool]] = []

    async def publish(text: str, replace: bool) -> None:
        updates.append((text, replace))

    class Segments(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"event":"agent_message","answer":"one<thi'
            yield b'nk>secret</th"}\r\n\r\n'
            assert updates == [("one", False)]
            yield b'data: {"event":"agent_message","answer":"ink> two<think>hidden"}\n\n'
            yield b'data: {"event":"message","answer":"<think>private</think>three"}\n\n'
            yield b'data: {"event":"message_replace","answer":"four<thi"}\n\n'
            yield b'data: {"event":"agent_message","answer":"nk>private</think>!"}\n\n'
            assert updates == [
                ("one", False),
                (" two", False),
                ("three", True),
                ("four", True),
                ("!", False),
            ]
            if end == "disconnect":
                return
            if end == "error":
                yield b'data: {"event":"error"}\n\n'
                return
            if end == "empty":
                yield b'data: {"event":"message_replace","answer":""}\n\n'
                assert updates[-1] == ("", True)
            if end == "incomplete":
                yield b'data: {"event":"agent_message","answer":"<think>unfinished"}\n\n'
            yield b'data: {"event":"message_end","conversation_id":"session"}\n\n'

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Segments())

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        run = Run("query", "op", on_answer=publish)
        if end == "message_end":
            assert await dify.execute(client, "agent", run) == "four!"
            assert run.session == "session"
        else:
            with pytest.raises(Rejected if end == "error" else ValueError):
                await dify.execute(client, "agent", run)
            assert run.session is None


async def test_agent_closing_message_replaces_streamed_fragments() -> None:
    async with stream(
        {"event": "agent_message", "answer": "hel"},
        {"event": "agent_message", "answer": "lo"},
        {"event": "message", "answer": "hello"},
        {"event": "message_end"},
    ) as client:
        run = Run("query", "op")
        assert await dify.execute(client, "agent", run) == "hello"
        assert run.session == "session"


async def test_chatflow_does_not_publish_a_failed_workflow_after_message_end() -> None:
    async with stream(
        {"event": "workflow_started"},
        {"event": "message", "answer": "partial"},
        {"event": "message_end"},
        {"event": "workflow_finished", "data": {"status": "failed"}},
    ) as client:
        run = Run("query", "op")
        with pytest.raises(Rejected):
            await dify.execute(client, "chatflow", run)
        assert run.session is None


async def test_disconnected_chatflow_retains_started_task_but_no_partial_result() -> None:
    accepted: list[str] = []

    async def started(remote_id: str) -> None:
        accepted.append(remote_id)

    class Incomplete(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"event":"workflow_started","task_id":"started"}\n\n'
            assert accepted == ["started"]
            yield b'data: {"event":"message","answer":"partial"}\n\n'
            yield b'data: {"event":"message_end","conversation_id":"session"}\n\n'
            raise httpx.ReadError("disconnected")

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Incomplete()
        )

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        run = Run("query", "op", on_started=started)
        with pytest.raises(httpx.ReadError):
            await dify.execute(client, "chatflow", run)
        assert run.remote_id == "started"
        assert run.session is None


@pytest.mark.parametrize("finish", ["before", "after", "direct"])
async def test_chatflow_completion_requires_the_terminals_of_its_own_path(finish: str) -> None:
    events: list[dict[str, Any]] = [{"event": "message", "answer": "ok"}, {"event": "message_end"}]
    if finish != "direct":
        events.insert(0, {"event": "workflow_started"})
        events.insert(
            2 if finish == "before" else 3,
            {"event": "workflow_finished", "data": {"status": "succeeded"}},
        )
    async with stream(*events) as client:
        run = Run("query", "op")
        assert await dify.execute(client, "chatflow", run) == "ok"
        assert run.session == "session"


@pytest.mark.parametrize(
    "invalid",
    [
        [{"event": "message_end"}],
        [{"event": "agent_message", "answer": "hello"}, {"event": "message_end", "task_id": "x"}],
        [{"event": "agent_message", "answer": ""}, {"event": "message_end"}],
    ],
)
async def test_empty_or_mixed_agent_stream_never_yields_a_result(
    invalid: list[dict[str, Any]],
) -> None:
    async with stream(*invalid) as client:
        run = Run("query", "op")
        with pytest.raises(ValueError):
            await dify.execute(client, "agent", run)
        assert run.session is None


async def test_agent_message_replacement_does_not_publish_prior_content() -> None:
    async with stream(
        {"event": "agent_message", "answer": "unreleased"},
        {"event": "message_replace", "answer": "released"},
        {"event": "message_end"},
    ) as client:
        assert await dify.execute(client, "agent", Run("query", "op")) == "released"


@pytest.mark.parametrize("kind", ["agent", "chatflow"])
@pytest.mark.parametrize(
    ("position", "field"),
    [(0, "conversation_id"), (1, "conversation_id"), (2, "conversation_id"), (1, "message_id")],
)
async def test_continuation_rejects_foreign_frames(kind: str, position: int, field: str) -> None:
    events = [
        {"event": "message", "message_id": "msg", "answer": "a"},
        {"event": "message", "message_id": "msg", "answer": "b"},
        {"event": "message_end", "message_id": "msg"},
    ]
    events[position][field] = "foreign"
    run = Run("follow-up", "op", session="session")
    async with stream(*events) as client:
        with pytest.raises(ValueError):
            await dify.execute(client, kind, run)
    assert run.session == "session"
    assert run.remote_id == "task"


@pytest.mark.parametrize("kind", ["agent", "chatflow", "workflow"])
async def test_explicit_error_is_a_terminal_rejection_even_without_a_task_id(kind: str) -> None:
    async with stream({"event": "error", "task_id": None}) as client:
        with pytest.raises(Rejected):
            await dify.execute(client, kind, Run("query", "op", validated={"query": "query"}))


@pytest.mark.parametrize(
    ("kind", "variable", "text", "supported"),
    [
        ("workflow", "url", "合规", True),
        ("workflow", "query", "ok", False),
        ("workflow", "url", "long", False),
        ("chatflow", "query", "ok", False),
        ("agent", "query", "ok", False),
    ],
)
async def test_required_text_field_is_checked_before_sending(
    kind: str, variable: str, text: str, supported: bool
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and not request.content
        if request.url.path == "/v1/info":
            return httpx.Response(
                200, json={"mode": "advanced-chat" if kind == "chatflow" else kind}
            )
        assert request.url.path == "/v1/parameters"
        field = {"text-input": {"variable": "url", "required": True, "max_length": 2}}
        return httpx.Response(200, json={"user_input_form": [field]})

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        run = Run(text, "op", variable=variable)
        assert await probe(client, kind, run) is supported
        assert run.stoppable is supported


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        ("workflow", "/v1/workflows/tasks/task/stop"),
        ("chatflow", "/v1/chat-messages/task/stop"),
        ("agent", "/v1/chat-messages/task/stop"),
    ],
)
async def test_stop_receipt_cannot_confirm_the_remote_outcome(kind: str, path: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == path
        assert json.loads(request.content) == {"user": "original"}
        return httpx.Response(200, json={"result": "success"})

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        run = Run("query", "op", actor="original", remote_id="task")
        assert not await cancel(client, kind, run)


@pytest.mark.parametrize(
    "form",
    [
        [],
        [{"number": {"variable": "url", "required": True}}],
        [
            {"paragraph": {"variable": "url", "required": True}},
            {"file": {"variable": "input_file", "required": True}},
        ],
    ],
)
async def test_workflow_requires_a_supported_input_form(form: list[dict[str, Any]]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"mode": "workflow"})
        return httpx.Response(200, json={"user_input_form": form})

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        assert not await probe(client, "workflow", Run("query", "op", variable="url"))


async def test_workflow_only_sends_mapped_and_validated_inputs() -> None:
    run = Run("request", "op")
    run.mapping = {"flag": "approved", "count": "n", "city": "where", "name": "who"}
    run.inputs = {"approved": False, "n": 0, "where": "HK", "who": "Jo"}
    form = {
        "user_input_form": [
            {"checkbox": {"variable": "flag", "required": True}},
            {"number": {"variable": "count", "required": True}},
            {"select": {"variable": "city", "required": True, "options": ["HK"]}},
            {"text-input": {"variable": "name", "required": True, "max_length": 2}},
        ]
    }
    assert dify.accepts_input(form, "workflow", run)
    async with stream(
        {"event": "workflow_finished", "data": {"status": "succeeded", "outputs": {}}}
    ) as client:
        requests = []

        async def observe(request: httpx.Request) -> None:
            requests.append(json.loads(request.content)["inputs"])

        client.event_hooks["request"].append(observe)
        await dify.execute(client, "workflow", run)
        assert requests == [{"flag": False, "count": 0, "city": "HK", "name": "Jo"}]
        assert requests[0]["flag"] is False
    for key, value in (
        ("where", "LA"),
        ("who", "Joe"),
        ("n", False),
        ("approved", 0),
        ("unknown", 2),
    ):
        run.inputs = {"approved": False, "n": 0, "where": "HK", "who": "Jo", key: value}
        assert not dify.accepts_input(form, "workflow", run)


def test_missing_required_field_on_database_workflow_asks_before_sending() -> None:
    run = Run("request", "op")
    run.mapping = {"question": "query"}
    form = {
        "user_input_form": [
            {"text-input": {"variable": "question", "required": True}},
            {"number": {"variable": "limit", "required": True}},
        ]
    }
    assert not dify.accepts_input(form, "workflow", run)
    assert set(run.missing) == {"limit"}
    run.inputs = {"limit": 0}
    assert dify.accepts_input(form, "workflow", run)
    assert run.validated == {"question": "request", "limit": 0}


@pytest.mark.parametrize("kind", ["chatflow", "agent"])
async def test_publishes_only_visible_text_across_split_thinking_tags(kind: str) -> None:
    event = "message" if kind == "chatflow" else "agent_message"
    async with stream(
        {"event": event, "answer": "<thi"},
        {"event": event, "answer": "nk>draft\nnotes</think>\n\nfinal"},
        {"event": event, "answer": "<think>more</think> answer"},
        {"event": "message_end"},
    ) as client:
        assert await dify.execute(client, kind, Run("query", "op")) == "final answer"


@pytest.mark.parametrize("answer", ["<think>draft</think>", "<think>unfinished"])
async def test_chatflow_never_publishes_reasoning_alone(answer: str) -> None:
    async with stream(
        {"event": "message", "answer": answer},
        {"event": "message_end"},
    ) as client:
        with pytest.raises(ValueError):
            await dify.execute(client, "chatflow", Run("query", "op"))


@pytest.mark.parametrize("kind", ["workflow", "chatflow"])
def test_query_mapping_accepts_only_an_identical_redundant_result_field(kind: str) -> None:
    form = {"user_input_form": [{"text-input": {"variable": "code", "required": True}}]}
    mapping = {"code": "query"}
    run = Run("verified", "op", mapping=mapping, inputs={"code": "verified"})
    assert dify.accepts_input(form, kind, run)
    assert run.validated == {"code": "verified"}
    assert run.mapping == {"code": "code"}  # Preserve the delivered field as the source.
    assert mapping == {"code": "query"}

    for inputs in ({"code": "other"}, {"unmapped": "verified"}):
        rejected = Run("verified", "op", mapping=mapping, inputs=inputs)
        assert not dify.accepts_input(form, kind, rejected)
        assert rejected.validated is None


def test_agent_form_keeps_query_separate_and_preserves_falsy_values() -> None:
    form = {
        "opening_statement": "Do not send",
        "user_input_form": [
            {"paragraph": {"variable": "query", "label": "Description", "required": True}},
            {"number": {"variable": "count", "required": True, "default": 2}},
            {"checkbox": {"variable": "flag", "required": True, "default": False}},
            {"number": {"variable": "limit", "required": False, "default": 0}},
        ],
    }
    run = Run("task", "op", inputs={"count": 0})
    assert not dify.accepts_input(form, "agent", run)
    assert set(run.missing) == {"query"}
    assert run.missing["query"]["description"] == "Description"
    run.inputs["query"] = "answer"
    assert dify.accepts_input(form, "agent", run)
    assert run.validated == {"query": "answer", "count": 0, "flag": False, "limit": 0}
    assert run.validated["flag"] is False
    run.inputs["query"] = {"result_ref": "forged", "path": "/value"}
    assert not dify.accepts_input(form, "agent", run)


def test_agent_file_rules_apply_media_limits_and_transfer_methods() -> None:
    from cubeplex.models.attachment import Attachment
    from cubeplex.services.agent_adapters.dify_files import allowed

    row = Attachment(filename="chart.PNG", mime_type="image/png", size_bytes=1048576)
    spec = {
        "allowed_file_types": ["image"],
        "allowed_file_extensions": ["png"],
        "allowed_file_upload_methods": ["local_file"],
    }
    system = {"image_file_size_limit": 1, "file_size_limit": 10}
    assert allowed(row, spec, system)
    assert allowed(row, {**spec, "allowed_file_types": ["custom"]}, system)
    assert not allowed(row, {**spec, "allowed_file_types": ["document"]}, system)
    assert not allowed(row, {**spec, "allowed_file_extensions": [".jpg"]}, system)
    assert not allowed(row, {**spec, "allowed_file_upload_methods": ["remote_url"]}, system)
    row.size_bytes += 1
    assert not allowed(row, spec, system)


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "dify_access"), (422, "dify_input"), (400, "rejected")]
)
async def test_agent_http_refusal_hides_unrecognized_provider_details(
    status: int, reason: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"code": "private-code", "message": "private-error"})

    async with httpx.AsyncClient(
        base_url="https://service/v1", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(dify.Refusal) as caught:
            await dify.execute(client, "agent", Run("hello", "operation"))
        assert caught.value.reason == reason
        assert "private" not in str(caught.value)


async def test_agent_continuation_reuses_only_validated_file_references() -> None:
    from cubeplex.models.attachment import Attachment
    from cubeplex.services.agent_adapters.dify_files import prepare_managed

    field = {
        "variable": "chart",
        "required": True,
        "allowed_file_types": ["image"],
        "allowed_file_upload_methods": ["local_file"],
    }
    form = {"user_input_form": [{"file": field}]}
    run = Run("again", "op", session="saved", inputs={"chart": {"file_id": "f", "version": 1}})
    assert dify.accepts_input(form, "agent", run)
    row = Attachment(filename="chart.png", mime_type="image/png", size_bytes=100)
    saved = {"chart": {"upload_file_id": "original"}}
    async with stream() as client:
        with pytest.raises(ValueError):
            await prepare_managed(client, run, form, {("f", 1): row}, None, {})
        await prepare_managed(client, run, form, {("f", 1): row}, None, saved)
    assert run.validated == saved and run.files == []
