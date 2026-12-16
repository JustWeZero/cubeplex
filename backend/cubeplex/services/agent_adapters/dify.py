import json
from typing import Any

import httpx

from .wire import Rejected, Run, event_documents, match_identifier, read_object

MODES = {"workflow": "workflow", "chatflow": "advanced-chat", "agent": "agent"}

# Only these local codes may enter operation state or the member-facing response.
REASONS = {
    "invalid_param": "dify_input",
    "unauthorized": "dify_access",
    "forbidden": "dify_access",
    "app_unavailable": "dify_app",
    "app_api_disabled": "dify_app",
    "provider_not_initialize": "dify_provider",
    "model_currently_not_support": "dify_model",
    "completion_request_error": "dify_completion",
    "provider_quota_exceeded": "dify_quota",
    "rate_limit_error": "dify_quota",
    "too_many_requests": "dify_concurrency",
    "conversation_not_found": "dify_session",
    "workflow_failed": "dify_workflow",
}


class Refusal(Rejected):
    def __init__(self, code: object, message: object = None) -> None:
        super().__init__()
        self.reason = REASONS.get(code, "rejected") if isinstance(code, str) else "rejected"
        # Some workflow streams wrap model quota errors in a generic invalid_param event.
        if code == "invalid_param" and isinstance(message, str):
            detail = message[:1024].casefold()
            if ("model" in detail and "quota" in detail) or ("模型" in detail and "额度" in detail):
                self.reason = "dify_quota"


def supports(info: dict[str, Any], kind: str) -> bool:
    return kind in MODES and info.get("mode") == MODES[kind]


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
    session = run.session
    message_id = None
    message_ended = False
    waiting_for_workflow = False
    async with client.stream("POST", path, json=body, follow_redirects=False) as response:
        if response.status_code in (400, 401, 403, 404, 422, 429):
            try:
                error = await read_object(response)
            except (ValueError, httpx.HTTPError):
                error = {}
            raise Refusal(error.get("code"), error.get("message"))
        async for item in event_documents(response):
            if item.get("task_id") is not None:
                await run.accept(item["task_id"])
            event = item.get("event")
            if kind != "workflow":
                if "conversation_id" in item or event == "message_end":
                    session = match_identifier(session, item.get("conversation_id"))
                if "message_id" in item:
                    message_id = match_identifier(message_id, item["message_id"])
            if event == "error":
                raise Refusal(item.get("code"), item.get("message"))
            if event == "workflow_started":
                waiting_for_workflow = True
            elif event == "workflow_finished":
                details = item["data"]
                if details["status"] in ("failed", "stopped", "partial-succeeded"):
                    raise Refusal("workflow_failed")
                if details["status"] != "succeeded":
                    raise ValueError("Unconfirmed workflow status")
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
                message_ended = True
            # Chatflow may answer directly without starting a workflow.
            if message_ended and not waiting_for_workflow:
                result = "".join(answer)
                if not result.strip():
                    raise ValueError("Empty response")
                run.session = session
                return result
    raise ValueError("Incomplete stream")
