import json
import math
import re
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


def managed_refs(widget: str, value: Any) -> list[dict[str, Any]]:
    from cubeplex.services.orchestration.delegation import FileVersion

    refs = [value] if widget == "file" else value
    if not isinstance(refs, list) or not 1 <= len(refs) <= 32:
        raise ValueError
    return [FileVersion.model_validate(ref, strict=True).model_dump() for ref in refs]


def valid_input(widget: str, spec: dict[str, Any], value: Any) -> bool:
    if widget in ("file", "file-list"):
        try:
            refs = managed_refs(widget, value)
        except ValueError:
            return False
        limit = spec.get("max_length")
        return widget == "file" or limit is None or type(limit) is int and len(refs) <= limit
    if widget in ("text-input", "paragraph", "select"):
        limit = spec.get("max_length")
        if not isinstance(value, str) or (spec.get("required") and not value.strip()):
            return False
        if limit is not None and (type(limit) is not int or len(value) > limit):
            return False
        options = spec.get("options")
        return widget != "select" or (isinstance(options, list) and value in options)
    if widget == "number":
        return type(value) is int or (type(value) is float and math.isfinite(value))
    return widget in ("checkbox", "boolean") and type(value) is bool


def absent(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def accepts_input(parameters: dict[str, Any], kind: str, run: Run) -> bool:
    run.parameters = parameters
    run.validated = None
    run.form = parameters.get("user_input_form")
    run.missing.clear()
    fields = run.form
    if not isinstance(fields, list):
        return False
    mapping = dict(run.mapping or {}) if kind in ("workflow", "chatflow") else {}
    if kind == "workflow" and run.mapping is None:
        mapping = {run.variable: "query"}
    values = run.inputs.copy() if kind == "agent" else {"query": run.text, **run.inputs}
    seen: set[str] = set()
    result: dict[str, Any] = {}
    missing = {}
    for field in fields:
        if not isinstance(field, dict) or len(field) != 1:
            return False
        widget, spec = next(iter(field.items()))
        if not isinstance(spec, dict):
            return False
        name = spec.get("variable")
        if (
            not isinstance(name, str)
            or not name
            or name in seen
            or type(spec.get("required")) is not bool
        ):
            return False
        seen.add(name)
        if kind == "agent":
            mapping[name] = name
            if absent(values.get(name)):
                values.pop(name, None)
                if widget not in ("file", "file-list") and not absent(spec.get("default")):
                    values[name] = spec["default"]
        elif kind == "chatflow" or (kind == "workflow" and run.mapping is not None):
            if spec.get("required") is False and name not in mapping and name not in run.inputs:
                continue
            mapping.setdefault(name, name)
        if name not in mapping:
            if spec.get("required") is not False:
                return False
            continue
        key = mapping[name]
        if kind == "agent" and run.direct_files and widget in ("file", "file-list"):
            if key not in values or values[key] == []:
                if spec["required"]:
                    return False
                continue
            value = values[key]
            ids = [value] if widget == "file" else value
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(i, str) and 0 < len(i) <= 20 for i in ids)
            ):
                return False
            result[name] = value
            continue
        managed = kind == "agent" and widget in ("file", "file-list")
        if managed and values.get(key) == []:
            del values[key]
        scalar = widget in ("text-input", "paragraph", "number", "select", "checkbox", "boolean")
        if not key or not (managed or scalar):
            return False
        if widget == "select" and (
            not isinstance(spec.get("options"), list)
            or not spec["options"]
            or not all(isinstance(v, str) for v in spec["options"])
        ):
            return False
        limit = spec.get("max_length")
        if limit is not None and (type(limit) is not int or limit < 0):
            return False
        if key not in values:
            if spec.get("required") is not False:
                missing[key] = {
                    "type": widget,
                    "options": spec.get("options") if widget == "select" else None,
                    "max_length": spec.get("max_length"),
                }
                if kind == "agent" and isinstance(spec.get("label"), str):
                    missing[key]["description"] = spec["label"]
            continue
        if not valid_input(widget, spec, values[key]):
            return False
        result[name] = values[key]
    if mapping.keys() - seen:
        return False
    # A supervisor may supply the same value as both task text and a result reference.
    # Keep the reference for provenance, but never override a conflicting binding.
    redundant = run.inputs.keys() - set(mapping.values())
    for name in redundant:
        if (
            run.mapping is None
            or mapping.get(name) != "query"
            or run.inputs[name] != run.text
            or result.get(name) != run.text
        ):
            return False
    if missing:
        run.missing = missing
        return False
    if redundant:
        run.mapping = {**mapping, **{name: name for name in redundant}}
    run.validated = result
    return True


class _Answer:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.pending = ""
        self.depth = 0
        self.filtered = False

    def append(self, fragment: str) -> str:
        text = self.pending + fragment
        self.pending = ""
        visible: list[str] = []
        start = 0
        for tag in re.finditer(r"</?think>", text, re.IGNORECASE):
            self.filtered = True
            if not self.depth:
                visible.append(text[start : tag.start()])
            self.depth += -1 if tag[0].startswith("</") else 1
            if self.depth < 0:
                raise ValueError("Unexpected closing think tag")
            start = tag.end()

        # A tag may span any number of frames. Keep only its possible prefix.
        tail = text.rfind("<", start)
        if tail >= 0 and len(text) - tail < len("</think>"):
            suffix = text[tail:].lower()
            if "<think>".startswith(suffix) or "</think>".startswith(suffix):
                self.pending = text[tail:]
                text = text[:tail]
        if not self.depth:
            visible.append(text[start:])
        delta = "".join(visible)
        self.parts.append(delta)
        return delta

    def finish(self) -> str:
        if self.depth:
            raise ValueError("Incomplete thinking block")
        text = "".join(self.parts) + self.pending
        if not text.strip():
            raise ValueError("Empty response")
        return text.strip() if self.filtered else text


def public_event(event: str, data: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"event": event}
    if not isinstance(data, dict):
        return result
    node = data.get("node_id")
    if event.startswith("node_") and isinstance(node, str) and re.fullmatch(r"[\w-]{1,100}", node):
        result["node_id"] = node
    status = data.get("status")
    if status in ("running", "succeeded", "failed", "stopped", "partial-succeeded", "exception"):
        result["status"] = status
    elapsed = data.get("elapsed_time")
    if elapsed is not None and type(elapsed) in (int, float) and 0 <= elapsed <= 86400 * 365:
        result["elapsed_ms"] = round(elapsed * 1000)
    return result


def tool_update(
    raw: object, calls: dict[str, dict[str, Any]], authorization: str
) -> dict[str, Any] | None:
    """Replace provider identifiers with a stable first-seen position for this attempt."""
    if not isinstance(raw, dict):
        return None
    key, name, status = raw.get("id"), raw.get("tool_name"), raw.get("status")
    if not isinstance(key, str) or not key.strip() or not isinstance(status, str):
        return None
    if status not in {"started", "running", "succeeded", "failed", "cancelled", "not_executed"}:
        return None
    previous = calls.get(key)
    if previous:
        if previous["status"] not in {"started", "running"}:
            return None
        if status == "started" or previous["status"] == status:
            return None
        name = previous["name"]
    else:
        token = authorization.removeprefix("Bearer ")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[\w.:-]{1,128}", name)
            or (token and token in name)
        ):
            name = None
    update: dict[str, Any] = {
        "event": "tool_activity",
        "position": previous["position"] if previous else len(calls) + 1,
        "name": name,
        "status": status,
    }
    # A failure message can contain the entire tool response.
    if status == "failed":
        update["reason"] = (
            "no_result" if raw.get("error") == "Tool call did not return a result." else "failed"
        )
    calls[key] = update
    return update


async def execute(client: httpx.AsyncClient, kind: str, run: Run) -> str:
    body: dict[str, Any] = {"response_mode": "streaming", "user": run.actor or run.operation}
    if kind == "workflow":
        path = "workflows/run"
        if run.validated is None:
            raise ValueError("Workflow form has not been validated")
        body["inputs"] = run.validated
    else:
        path = "chat-messages"
        body.update(inputs=run.validated or {}, query=run.text)
        if run.files:
            body["files"] = run.files
        if run.session:
            body["conversation_id"] = run.session
    answer = _Answer()
    session = run.session
    calls: dict[str, dict[str, Any]] = {}
    answering = False
    workflow_id = None
    message_id = None
    message_ended = False
    waiting_for_workflow = False
    async with client.stream("POST", path, json=body, follow_redirects=False) as response:
        if response.status_code in (400, 401, 403, 404, 422, 429):
            try:
                error = await read_object(response)
            except (ValueError, httpx.HTTPError):
                error = {}
            if response.status_code in (401, 403):
                raise Refusal("unauthorized")
            if response.status_code == 422:
                raise Refusal("invalid_param")
            raise Refusal(error.get("code"), error.get("message"))
        async for item in event_documents(response):
            if item.get("task_id") is not None:
                await run.accept(item["task_id"])
            event = item.get("event")
            if run.on_progress and event in (
                "workflow_started",
                "workflow_finished",
                "node_started",
                "node_finished",
                "node_failed",
                "node_exception",
                "error",
            ):
                await run.on_progress(public_event(event, item.get("data")))
            elif kind != "workflow" and run.on_progress:
                # Never persist answer fragments, reasoning, tool arguments or observations.
                if event == "agent_thought" and kind == "agent":
                    update = tool_update(
                        item.get("tool_activity"),
                        calls,
                        response.request.headers.get("authorization", ""),
                    )
                    if update:
                        await run.on_progress(update)
                elif event == "agent_thought" and item.get("tool"):
                    await run.on_progress({"event": "tool_started"})
                elif event in ("message", "agent_message") and not answering:
                    answering = True
                    await run.on_progress({"event": "message_started"})
                elif event in ("message_replace", "message_end"):
                    await run.on_progress({"event": event})
            if kind != "workflow":
                if "workflow_run_id" in item:
                    workflow_id = match_identifier(workflow_id, item["workflow_run_id"])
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
            elif event in ("message", "agent_message", "message_replace"):
                replace = event == "message_replace" or (event == "message" and kind == "agent")
                if replace:
                    answer = _Answer()
                delta = answer.append(item["answer"])
                if kind == "agent" and run.on_answer and (delta or replace):
                    await run.on_answer(delta, replace)
            elif event == "message_end":
                message_ended = True
            # Chatflow may answer directly without starting a workflow.
            if message_ended and not waiting_for_workflow:
                result = answer.finish()
                run.session = session
                return result
    raise ValueError("Incomplete stream")
