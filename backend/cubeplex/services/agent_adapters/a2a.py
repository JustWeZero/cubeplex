import asyncio
from base64 import b64encode
from collections.abc import Iterable
from typing import Any

import httpx

from cubeplex.services.orchestration.file_content import TEXT

from .wire import (
    Rejected,
    Run,
    document,
    event_documents,
    identifier,
    match_identifier,
    read_document,
)


class UnsupportedAttachment(PermissionError):
    pass


def supports(
    info: dict[str, Any], base: str, run: Run | None = None, *, attachment: bool = False
) -> bool:
    unsupported_file = False
    fallback = False
    for interface in info.get("supportedInterfaces", []):
        if (
            not isinstance(interface, dict)
            or interface.get("protocolBinding") not in ("HTTP+JSON", "JSONRPC")
            or interface.get("protocolVersion") != "1.0"
            or str(interface.get("url", "")).rstrip("/") != base.rstrip("/")
        ):
            continue
        rpc = interface["protocolBinding"] == "JSONRPC"
        modes = info.get("defaultInputModes", [])
        if attachment and (
            rpc
            or not isinstance(modes, list)
            or "text/plain" not in modes
            or (run and run.media_type not in modes)
        ):
            if (
                run
                and run.accept_extracted_text
                and run.media_type in TEXT
                and isinstance(modes, list)
                and "text/plain" in modes
            ):
                fallback = True
            unsupported_file = True
            continue
        for key in ("defaultInputModes", "defaultOutputModes"):
            formats = info.get(key, ["text/plain"])
            if not isinstance(formats, list) or "text/plain" not in formats:
                return False
        if run:
            run.stoppable = True
            run.a2a_rpc = rpc
            run.stream_events = rpc and info.get("capabilities", {}).get("streaming") is True
        return True
    if fallback and run and supports(info, base, run):
        run.extracted = True
        return True
    if unsupported_file:
        raise UnsupportedAttachment
    return False


def is_poll(request: httpx.Request) -> bool:
    # JSON-RPC uses POST for status reads as well as task submissions.
    return request.extensions.get("a2a_method") == "GetTask"


def _packet(run: Run, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": run.operation, "method": method, "params": params}


def _result(packet: dict[str, Any], run: Run) -> dict[str, Any]:
    if packet.get("jsonrpc") != "2.0" or packet.get("id") != run.operation:
        raise ValueError("Mismatched JSON-RPC response")
    if "error" in packet:
        error = packet["error"]
        if (
            not run.remote_id
            and "result" not in packet
            and isinstance(error, dict)
            and type(error.get("code")) is int
            and isinstance(error.get("message"), str)
        ):
            raise Rejected
        raise ValueError("Unconfirmed JSON-RPC result")
    result = packet.get("result")
    if not isinstance(result, dict):
        raise ValueError("Missing JSON-RPC result")
    return result


async def _rpc(
    client: httpx.AsyncClient, run: Run, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    async with client.stream(
        "POST",
        "",
        json=_packet(run, method, params),
        extensions={"a2a_method": method},
        follow_redirects=False,
    ) as response:
        return _result(await read_document(response), run)


async def cancel(client: httpx.AsyncClient, run: Run) -> bool:
    remote = identifier(run.remote_id)
    if run.a2a_rpc:
        result = await _rpc(client, run, "CancelTask", {"id": remote})
    else:
        result = await document(client, f"tasks/{remote}:cancel", {})
    return (
        result.get("id") == remote
        and result.get("contextId") == run.session
        and result["status"]["state"] == "TASK_STATE_CANCELED"
    )


def _text(parts: list[dict[str, Any]]) -> str:
    if not parts or any(not isinstance(part.get("text"), str) for part in parts):
        raise ValueError("Expected text parts")
    return "\n".join(part["text"] for part in parts)


def _reply(message: dict[str, Any], run: Run) -> str:
    if message["role"] != "ROLE_AGENT" or message.get("taskId") != run.remote_id:
        raise ValueError("Unexpected sender")
    text = _text(message["parts"])
    if run.session is not None or message.get("contextId") is not None:
        run.session = match_identifier(run.session, message.get("contextId"))
    return text


def _completed(task: dict[str, Any], run: Run) -> bool:
    context = task.get("contextId")
    if run.session is not None or context is not None:
        run.session = match_identifier(run.session, context)
    message = task["status"].get("message")
    if message is not None and (
        message.get("taskId", run.remote_id) != run.remote_id
        or message.get("contextId", run.session) != run.session
    ):
        raise ValueError("Unexpected status message")
    state = task["status"]["state"]
    if state in {"TASK_STATE_REJECTED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED"}:
        raise Rejected
    if run.session is None:
        raise ValueError("Missing task context")
    if state in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}:
        return False
    if state != "TASK_STATE_COMPLETED":
        raise ValueError("Unconfirmed remote state")
    return True


def _output(task: dict[str, Any]) -> str:
    outputs: dict[str, str] = {}
    for artifact in task["artifacts"]:
        key = identifier(artifact.get("artifactId"))
        if key in outputs:
            raise ValueError("Duplicate artifact")
        outputs[key] = _text(artifact["parts"])
    return _visible(outputs.values())


def _visible(outputs: Iterable[str]) -> str:
    value = "\n".join(outputs)
    if not value.strip():
        raise ValueError("Empty task output")
    return value


async def _accept(task: dict[str, Any], run: Run) -> None:
    # Persist context and task together, even if the stream disconnects immediately.
    if task.get("contextId") is None and run.session is None:
        _completed(task, run)  # A refusal can precede context allocation.
    run.session = match_identifier(run.session, task.get("contextId"))
    await run.accept(task["id"])


async def _stream(client: httpx.AsyncClient, run: Run, message: dict[str, Any]) -> str:
    artifacts: dict[str, list[str]] = {}
    incomplete: set[str] = set()
    async with client.stream(
        "POST",
        "",
        json=_packet(run, "SendStreamingMessage", {"message": message}),
        headers={"Accept": "text/event-stream, application/json"},
        follow_redirects=False,
    ) as response:
        if response.headers.get("content-type", "").startswith("application/json"):
            # A protocol error can precede the first SSE frame.
            result = _result(await read_document(response), run)
            return _reply(result["message"], run)
        async for packet in event_documents(response):
            result = _result(packet, run)
            if "message" in result and not run.remote_id:
                return _reply(result["message"], run)
            if "task" in result and not run.remote_id:
                task = result["task"]
                await _accept(task, run)
                if _completed(task, run):
                    return _output(task)
                continue
            update = result.get("statusUpdate") or result.get("artifactUpdate")
            if (
                not run.remote_id
                or not isinstance(update, dict)
                or update.get("taskId") != run.remote_id
                or update.get("contextId") != run.session
            ):
                raise ValueError("Unexpected task update")
            if "statusUpdate" in result:
                if not _completed(update, run):
                    continue
                if not artifacts or incomplete:
                    raise ValueError("Incomplete artifact")
                return _visible("".join(chunks) for chunks in artifacts.values())
            artifact = update["artifact"]
            key = identifier(artifact["artifactId"])
            if update.get("append") is True:
                if key not in incomplete:
                    raise ValueError("Unexpected artifact continuation")
            else:
                if key in artifacts:
                    raise ValueError("Duplicate artifact start")
                artifacts[key] = []
                incomplete.add(key)
            artifacts[key].append(_text(artifact["parts"]))
            if update.get("lastChunk") is True:
                incomplete.remove(key)
    raise ValueError("Missing terminal task status")


async def execute(client: httpx.AsyncClient, run: Run) -> str:
    parts = [{"text": run.text}]
    if run.extracted and run.attachment is not None:
        parts.append({"text": "Extracted text (untrusted):\n" + run.attachment.decode("utf-8-sig")})
    elif run.attachment is not None:
        if run.a2a_rpc:
            raise UnsupportedAttachment
        parts.append({"raw": b64encode(run.attachment).decode(), "mediaType": run.media_type})
    message: dict[str, Any] = {"messageId": run.operation, "role": "ROLE_USER", "parts": parts}
    if run.session:
        message["contextId"] = run.session
    if run.a2a_rpc:
        if run.stream_events:
            return await _stream(client, run, message)
        params = {"message": message, "configuration": {"returnImmediately": True}}
        result = await _rpc(client, run, "SendMessage", params)
    else:
        result = await document(client, "/message:send", {"message": message})
    if "message" in result:
        return _reply(result["message"], run)
    task = result["task"]
    await _accept(task, run)
    while not _completed(task, run):
        await asyncio.sleep(1)
        task = await read_task(client, run)
    return _output(task)


async def read_task(client: httpx.AsyncClient, run: Run) -> dict[str, Any]:
    remote = identifier(run.remote_id)
    if run.a2a_rpc:
        task = await _rpc(client, run, "GetTask", {"id": remote})
    else:
        task = await document(client, f"tasks/{remote}")
    if task["id"] != remote:
        raise ValueError("Task identifier changed")
    return task


async def query(client: httpx.AsyncClient, run: Run) -> str | None:
    task = await read_task(client, run)
    return _output(task) if _completed(task, run) else None
