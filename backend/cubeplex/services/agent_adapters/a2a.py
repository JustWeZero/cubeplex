import asyncio
from base64 import b64encode
from typing import Any

import httpx

from .wire import Rejected, Run, document, identifier


def supports(info: dict[str, Any], base: str) -> bool:
    return any(
        interface.get("protocolBinding") == "HTTP+JSON"
        and interface.get("protocolVersion") == "1.0"
        and str(interface.get("url", "")).rstrip("/") == base.rstrip("/")
        for interface in info.get("supportedInterfaces", [])
    )


async def execute(client: httpx.AsyncClient, run: Run) -> str:
    parts = [{"text": run.text}]
    if run.attachment is not None:
        parts.append({"raw": b64encode(run.attachment).decode(), "mediaType": "text/plain"})
    message: dict[str, Any] = {"messageId": run.operation, "role": "ROLE_USER", "parts": parts}
    if run.session:
        message["contextId"] = run.session
    result = await document(client, "/message:send", {"message": message})
    if "message" in result:
        reply = result["message"]
        if reply["role"] != "ROLE_AGENT":
            raise ValueError("Unexpected sender")
        run.session = identifier(reply["contextId"]) if reply.get("contextId") else None
        outputs = reply["parts"]
    else:
        task = result["task"]
        run.remote_id = identifier(task["id"])
        state = task["status"]["state"]
        while state in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}:
            await asyncio.sleep(1)
            task = await document(client, f"tasks/{run.remote_id}")
            if task["id"] != run.remote_id:
                raise ValueError("Task identifier changed")
            state = task["status"]["state"]
        if state in {"TASK_STATE_REJECTED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED"}:
            raise Rejected
        if state != "TASK_STATE_COMPLETED":
            raise ValueError("Unconfirmed remote state")
        run.session = identifier(task["contextId"])
        outputs = [part for artifact in task["artifacts"] for part in artifact["parts"]]
    return "\n".join(part["text"] for part in outputs)
