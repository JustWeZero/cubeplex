import json
from typing import Any

import httpx
import pytest

from cubeplex.services.agent_adapters import a2a, probe
from cubeplex.services.agent_adapters.wire import Rejected, Run


async def test_a2a_records_the_remote_operation_before_waiting_for_output() -> None:
    run = Run("question", "op")
    accepted: list[str] = []

    async def started(remote_id: str) -> None:
        accepted.append(remote_id)

    run.on_started = started

    def respond(request: httpx.Request) -> httpx.Response:
        task: dict[str, Any] = {"id": "remote", "contextId": "session"}
        if request.method == "POST":
            task["status"] = {"state": "TASK_STATE_SUBMITTED"}
            return httpx.Response(200, json={"task": task})
        assert accepted == ["remote"]
        task["status"] = {"state": "TASK_STATE_COMPLETED"}
        task["artifacts"] = [{"artifactId": "response", "parts": [{"text": "published"}]}]
        return httpx.Response(200, json=task)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await a2a.execute(client, run) == "published"
        assert accepted == ["remote"]
        with pytest.raises(ValueError):
            await run.accept("another")


def test_managed_formats_reject_wrong_mime_and_oversize() -> None:
    from io import BytesIO
    from zipfile import ZipFile

    from PIL import Image

    from cubeplex.services.orchestration.file_content import validate

    image = BytesIO()
    Image.new("RGB", (1, 1)).save(image, format="PNG")
    validate(image.getvalue(), "image/png")
    with pytest.raises(ValueError):
        validate(image.getvalue(), "image/jpeg")
    with pytest.raises(ValueError):
        validate(b"x" * 1048577, "text/plain")
    with pytest.raises(ValueError):
        validate(b"%PDF-1.4\\n%%EOF", "text/plain")
    document = BytesIO()
    with ZipFile(document, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
    validate(
        document.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    with pytest.raises(KeyError):
        validate(
            document.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )


def card() -> dict[str, Any]:
    return {
        "supportedInterfaces": [
            {"url": "https://service/", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": True},
        "defaultInputModes": ["text/plain"],
    }


def event(result: dict[str, Any], operation: str = "op") -> str:
    data = json.dumps({"jsonrpc": "2.0", "id": operation, "result": result})
    return "data: " + data.replace(', "result"', ',\r\ndata: "result"') + "\r\n\r\n"


def artifact(text: str, *, append: bool, last: bool, task_id: str = "remote") -> str:
    return event(
        {
            "artifactUpdate": {
                "taskId": task_id,
                "contextId": "ctx",
                "artifact": {"artifactId": "answer", "parts": [{"text": text}]},
                "append": append,
                "lastChunk": last,
            }
        }
    )


async def test_a2a_stream_appends_text_by_artifact_and_requires_terminal_status() -> None:
    run = Run("/stream", "op")
    submitted = event(
        {"task": {"id": "remote", "contextId": "ctx", "status": {"state": "TASK_STATE_SUBMITTED"}}}
    )
    terminal = event(
        {
            "statusUpdate": {
                "taskId": "remote",
                "contextId": "ctx",
                "status": {"state": "TASK_STATE_COMPLETED"},
            }
        }
    )
    chunks = (
        ": ping\r\n\r\n"
        + submitted
        + artifact("Hello", append=False, last=False)
        + artifact(" from", append=True, last=False)
        + artifact(" A2A", append=True, last=True)
    )
    stream = chunks + terminal

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=card())
        packet = json.loads(request.content)
        assert packet["method"] == "SendStreamingMessage" and request.url.path == "/"
        assert packet["params"]["message"]["messageId"] == "op"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=stream)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, "a2a", run)
        assert await a2a.execute(client, run) == "Hello from A2A"
        assert run.session == "ctx" and run.remote_id == "remote"
        for invalid_stream in (
            chunks,
            submitted + artifact("partial", append=False, last=False) + terminal,
            submitted + artifact("wrong", append=False, last=True, task_id="other") + terminal,
            submitted + artifact("missing", append=True, last=True) + terminal,
            chunks + artifact("overwrite", append=False, last=True) + terminal,
            chunks + terminal.replace('"ctx"', '"other"'),
            chunks + terminal.replace('"op"', '"other"'),
            "data: " + "x" * 4194304,
        ):
            stream = invalid_stream
            invalid = Run("/stream", "op")
            assert await probe(client, "a2a", invalid)
            with pytest.raises(ValueError):
                await a2a.execute(client, invalid)


async def test_a2a_jsonrpc_does_not_follow_card_or_redirect_and_rejects_files() -> None:
    info = card()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "service"
        if request.method == "GET":
            return httpx.Response(200, json=info)
        return httpx.Response(307, headers={"location": "https://other/"})

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        run = Run("/echo local", "op")
        interface = info["supportedInterfaces"][0]
        interface["url"] = "https://other/"
        assert not await probe(client, "a2a", run)
        interface["url"] = "https://service/"
        interface["protocolVersion"] = "0.3"
        assert not await probe(client, "a2a", run)
        interface["protocolVersion"] = "1.0"
        with pytest.raises(a2a.UnsupportedAttachment):
            await probe(client, "a2a", run, attachment=True)
        assert await probe(client, "a2a", run)
        with pytest.raises(httpx.HTTPStatusError):
            await a2a.execute(client, run)


async def test_a2a_correlates_immediate_jsonrpc_errors_and_messages() -> None:
    packet: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": "unrelated",
        "error": {"code": -32603, "message": "Simulated error"},
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=card())
        return httpx.Response(200, json=packet)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        run = Run("/error", "op")
        assert await probe(client, "a2a", run)
        with pytest.raises(ValueError):
            await a2a.execute(client, run)
        packet["id"] = "op"
        with pytest.raises(Rejected):
            await a2a.execute(client, run)
        packet.pop("error")
        message = {"role": "ROLE_AGENT", "parts": [{"text": "hi"}], "contextId": "session"}
        packet["result"] = {"message": message}
        assert await a2a.execute(client, run) == "hi"
        assert run.session == "session" and run.remote_id is None


@pytest.mark.parametrize(
    ("binding", "reply"),
    [
        (binding, reply)
        for binding in ("http", "rpc", "sse")
        for reply in ("message", "missing_context", "task", "poll")
        if (binding, reply) != ("sse", "poll")
    ],
)
async def test_followup_rejects_a_different_context(binding: str, reply: str) -> None:
    run = Run(
        "continue", "op", "original", a2a_rpc=binding != "http", stream_events=binding == "sse"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        polling = request.method == "GET" or json.loads(request.content).get("method") == "GetTask"
        result: dict[str, Any]
        if polling:
            result = {
                "id": "remote",
                "contextId": "foreign",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": "unrelated"}]}],
            }
        elif reply in {"message", "missing_context"}:
            message = {"messageId": "reply", "role": "ROLE_AGENT", "parts": [{"text": "secret"}]}
            if reply == "message":
                message["contextId"] = "foreign"
            result = {"message": message}
        else:
            result = {
                "task": {
                    "id": "remote",
                    "contextId": "original" if reply == "poll" else "foreign",
                    "status": {
                        "state": "TASK_STATE_WORKING" if reply == "poll" else "TASK_STATE_COMPLETED"
                    },
                    "artifacts": [{"parts": [{"text": "unrelated"}]}],
                }
            }
        if binding == "sse":
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, text=event(result)
            )
        if binding == "rpc":
            result = {"jsonrpc": "2.0", "id": "op", "result": result}
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ValueError):
            await a2a.execute(client, run)
    assert run.session == "original"
    if reply == "poll":
        assert run.remote_id == "remote"


@pytest.mark.parametrize("ids", [[], [None], ["one", "one"]])
async def test_a2a_recovery_requires_unambiguous_artifacts(ids: list[str | None]) -> None:
    def read(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "task",
                "contextId": "case",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [
                    {"artifactId": key, "parts": [{"text": "unverified"}]} for key in ids
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(read)
    ) as client:
        with pytest.raises(ValueError):
            await a2a.query(client, Run("", "operation", "case", "task"))


def test_a2a_does_not_offer_text_to_an_image_only_agent() -> None:
    assert not a2a.supports({**card(), "defaultInputModes": ["image/png"]}, "https://service")
