import json
from typing import Any

import httpx

from .wire import Rejected, Run, event_documents, identifier


def supports(info: dict[str, Any], kind: str) -> bool:
    modes = {"workflow": "workflow", "chatflow": "advanced-chat", "agent": "agent"}
    return kind in modes and info.get("mode") == modes[kind]


def accepts_input(parameters: dict[str, Any], kind: str, run: Run) -> bool:
    """Chat sends only query. Workflow binds one declared text field."""
    fields = parameters.get("user_input_form")
    if not isinstance(fields, list):
        return False
    matched = False
    for field in fields:
        if not isinstance(field, dict) or len(field) != 1:
            return False
        widget, spec = next(iter(field.items()))
        if not isinstance(spec, dict):
            return False
        if kind != "workflow" or spec.get("variable") != run.variable:
            if spec.get("required") is not False:
                return False
            continue
        if matched or widget not in ("text-input", "paragraph"):
            return False
        limit = spec.get("max_length")
        if limit is not None and (type(limit) is not int or len(run.text) > limit):
            return False
        matched = True
    return kind != "workflow" or matched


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
    answer: list[str] = []
    session = None
    waiting_for_workflow = False
    async with client.stream("POST", path, json=body, follow_redirects=False) as response:
        async for item in event_documents(response):
            if item.get("task_id") is not None:
                await run.accept(item["task_id"])
            event = item.get("event")
            if event == "error":
                raise Rejected
            if event == "workflow_started":
                waiting_for_workflow = True
            elif event == "workflow_finished":
                details = item["data"]
                if details["status"] != "succeeded":
                    raise Rejected
                if kind == "workflow":
                    return json.dumps(details["outputs"], ensure_ascii=False, allow_nan=False)
                waiting_for_workflow = False
            elif kind == "workflow":
                continue
            elif event == "message_replace" or (event == "message" and kind == "agent"):
                # Agent apps repeat the complete answer after the agent_message fragments.
                answer = [item["answer"]]
            elif event in ("message", "agent_message"):
                answer.append(item["answer"])
            elif event == "message_end":
                session = identifier(item["conversation_id"])
            # Chatflow may answer directly without starting a workflow.
            if session and not waiting_for_workflow:
                result = "".join(answer)
                if not result.strip():
                    raise ValueError("Empty response")
                run.session = session
                return result
    raise ValueError("Incomplete stream")
