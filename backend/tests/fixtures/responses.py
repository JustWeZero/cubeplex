"""Consistent Responses API events for model and TLS tests."""

from typing import Any


def response_events(item: dict[str, Any]) -> list[dict[str, Any]]:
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
