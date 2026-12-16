"""Validate private Chat Completions deltas before CubeLoop emits text or runs tools."""

import json
from collections.abc import AsyncIterator
from typing import Any

from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletionChunk


def validate_arguments(value: str) -> None:
    arguments = json.loads(value)
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object")
    json.dumps(arguments, allow_nan=False)


class VisibleText:
    """Suppress inline Qwen reasoning even when a delimiter spans several deltas."""

    def __init__(self) -> None:
        self.pending = ""
        self.hidden = False

    def feed(self, content: str, *, final: bool) -> str:
        text = self.pending + content
        visible = ""
        self.pending = ""
        while text:
            marker = "</think>" if self.hidden else "<think>"
            before, found, rest = text.partition(marker)
            if not found:
                if not final:
                    for length in range(len(marker) - 1, 0, -1):
                        if before.endswith(marker[:length]):
                            self.pending = before[-length:]
                            before = before[:-length]
                            break
                if not self.hidden:
                    visible += before
                break
            if not self.hidden:
                visible += before
            self.hidden = not self.hidden
            text = rest
        if final and self.hidden:
            raise ValueError("Model returned unfinished inline reasoning")
        return visible


class CheckedChatStream(AsyncStream[ChatCompletionChunk]):
    async def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
        text = VisibleText()
        calls: dict[int, tuple[str, str, list[str]]] = {}
        finished = False
        completion_id = None
        async with self:
            async for chunk in super().__aiter__():
                if not chunk.id or completion_id not in (None, chunk.id):
                    raise ValueError("Chat completion identifier changed")
                completion_id = chunk.id
                if chunk.choices:
                    if len(chunk.choices) != 1 or chunk.choices[0].index != 0:
                        raise ValueError("Expected a single chat completion choice")
                    choice = chunk.choices[0]
                    delta = choice.delta
                    if finished and (delta.content or delta.tool_calls):
                        raise ValueError("Model sent output after its finish reason")
                    for call in delta.tool_calls or []:
                        name = call.function.name if call.function else None
                        if call.index not in calls:
                            if not call.id or not name:
                                raise ValueError("Missing id or function name in first tool delta")
                            calls[call.index] = (call.id, name, [])
                        else:
                            first_id, first_name, _ = calls[call.index]
                            if (call.id and call.id != first_id) or (name and name != first_name):
                                raise ValueError(
                                    "Tool id or function name changed during streaming"
                                )
                        if call.function and call.function.arguments:
                            calls[call.index][2].append(call.function.arguments)
                    if choice.finish_reason:
                        if choice.finish_reason not in {"stop", "tool_calls"}:
                            raise ValueError("Model output was cut short")
                        if (choice.finish_reason == "tool_calls") != bool(calls):
                            raise ValueError("Tool calls do not match the model's finish reason")
                        if len({value[0] for value in calls.values()}) != len(calls):
                            raise ValueError("Model reused a tool call id")
                        # CubeLoop tolerates partial JSON for streaming previews. Never
                        # dispatch a tool based on a repaired or incomplete argument.
                        for _, _, parts in calls.values():
                            validate_arguments("".join(parts))
                        finished = True
                    delta.content = text.feed(delta.content or "", final=finished) or None
                yield chunk
        if not finished:
            raise ValueError("Model stream ended without a finish reason")


class LocalChatClient(AsyncOpenAI):
    async def request(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("stream"):
            kwargs["stream_cls"] = CheckedChatStream
        return await super().request(*args, **kwargs)
