import json
from typing import Any

import httpx

from .wire import Rejected, Run, identifier


def supports(info: dict[str, Any], kind: str) -> bool:
    modes = {"workflow": "workflow", "chatflow": "advanced-chat", "agent": "agent-chat"}
    return kind in modes and info.get("mode") == modes[kind]


async def execute(client: httpx.AsyncClient, kind: str, run: Run) -> str:
    body: dict[str, Any] = {"response_mode": "streaming", "user": run.actor or run.operation}
    if kind == "workflow":
        path = "workflows/run"
        body["inputs"] = {run.variable: run.text}
    else:
        path = "chat-messages"
        body.update(inputs={}, query=run.text)
        if run.session:
            body["conversation_id"] = run.session
    answer = []
    async with client.stream("POST", path, json=body, follow_redirects=False) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if response.num_bytes_downloaded > 4194304:
                raise ValueError("Oversized response")
            if not line.startswith("data:"):
                continue
            item = json.loads(line[5:])
            if item.get("task_id"):
                run.remote_id = identifier(item["task_id"])
            event = item.get("event")
            if event == "error":
                raise Rejected
            if kind == "workflow":
                if event == "workflow_finished":
                    details = item["data"]
                    if details["status"] != "succeeded":
                        raise Rejected
                    return json.dumps(details["outputs"], ensure_ascii=False, allow_nan=False)
            elif event in ("message", "agent_message"):
                answer.append(item["answer"])
            elif event == "message_end":
                run.session = identifier(item["conversation_id"])
                return "".join(answer)
    raise ValueError("Incomplete stream")
