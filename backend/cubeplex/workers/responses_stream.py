"""Require a completed Responses result before CubeLoop can commit the turn."""

from collections.abc import AsyncIterator
from typing import Any

from openai import AsyncOpenAI, AsyncStream
from openai.types.responses import ResponseStreamEvent

from .chat_stream import validate_arguments


def _identity(item: Any) -> tuple[str, ...]:
    if item.type not in {"message", "reasoning", "function_call"} or not item.id:
        raise ValueError("Unsupported or anonymous response item")
    if item.type == "function_call":
        if not item.name or not item.call_id or "|" in item.id or "|" in item.call_id:
            raise ValueError("Invalid function call identity")
        return (item.type, item.id, item.call_id, item.name)
    return (item.type, item.id)


def _output(item: Any) -> tuple[str, ...]:
    if getattr(item, "status", None) not in (None, "completed"):
        raise ValueError("Incomplete response item")
    identity = _identity(item)
    if item.type == "function_call":
        validate_arguments(item.arguments)
        return (*identity, item.arguments)
    if item.type == "message":
        if item.role != "assistant":
            raise ValueError("Unexpected response role")
        return (
            *identity,
            "".join(
                part.text if part.type == "output_text" else part.refusal for part in item.content
            ),
        )
    return identity


class CheckedResponsesStream(AsyncStream[ResponseStreamEvent]):
    async def __aiter__(self) -> AsyncIterator[ResponseStreamEvent]:
        response_id = None
        completed: list[tuple[str, ...]] = []
        current: tuple[str, ...] | None = None
        parts: list[str] = []
        arguments_done = False
        item_ids: set[str] = set()
        call_ids: set[str] = set()
        async with self:
            async for event in super().__aiter__():
                if event.type in {"response.failed", "response.incomplete", "error"}:
                    raise ValueError("Model did not complete the response")
                if (
                    event.type == "response.created"
                    or event.type == "response.queued"
                    or event.type == "response.in_progress"
                    or event.type == "response.completed"
                ):
                    response = event.response
                    if not response.id or response_id not in (None, response.id):
                        raise ValueError("Response identifier changed")
                    response_id = response.id
                if event.type == "response.output_item.added":
                    if current is not None or event.output_index != len(completed):
                        raise ValueError("Overlapping response items")
                    current = _identity(event.item)
                    if current[1] in item_ids:
                        raise ValueError("Repeated response item")
                    item_ids.add(current[1])
                    parts.clear()
                    if current[0] == "function_call":
                        if current[2] in call_ids:
                            raise ValueError("Repeated function call")
                        call_ids.add(current[2])
                        arguments_done = False
                elif (
                    event.type == "response.function_call_arguments.delta"
                    or event.type == "response.function_call_arguments.done"
                ):
                    if (
                        current is None
                        or arguments_done
                        or current[:2] != ("function_call", event.item_id)
                        or event.output_index != len(completed)
                    ):
                        raise ValueError("Unexpected function argument")
                    if event.type == "response.function_call_arguments.delta":
                        parts.append(event.delta)
                    else:
                        if event.name and event.name != current[3]:
                            raise ValueError("Function name changed")
                        if parts and "".join(parts) != event.arguments:
                            raise ValueError("Function arguments changed")
                        parts = [event.arguments]
                        arguments_done = True
                elif (
                    event.type == "response.output_text.delta"
                    or event.type == "response.refusal.delta"
                ):
                    if current != ("message", event.item_id) or event.output_index != len(
                        completed
                    ):
                        raise ValueError("Unexpected text delta")
                    parts.append(event.delta)
                elif event.type == "response.output_item.done":
                    if current != _identity(event.item) or event.output_index != len(completed):
                        raise ValueError("Unexpected response item")
                    item = _output(event.item)
                    if parts and "".join(parts) != item[-1]:
                        raise ValueError("Final response item differs from its deltas")
                    completed.append(item)
                    current = None
                elif event.type == "response.completed":
                    if (
                        event.response.status != "completed"
                        or event.response.error
                        or event.response.incomplete_details
                        or current is not None
                        or completed != [_output(item) for item in event.response.output]
                    ):
                        raise ValueError("Inconsistent final response")
                    yield event
                    return
                yield event
        raise ValueError("Model stream ended without response.completed")


class LocalResponsesClient(AsyncOpenAI):
    async def request(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("stream"):
            kwargs["stream_cls"] = CheckedResponsesStream
        return await super().request(*args, **kwargs)
