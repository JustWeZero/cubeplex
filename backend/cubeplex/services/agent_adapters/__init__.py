"""Read-only provider discovery at a deployment-configured HTTPS endpoint."""

import httpx

from . import a2a, dify, hermes
from .wire import Run, document, identifier


async def probe(
    client: httpx.AsyncClient, kind: str, run: Run | None = None, *, attachment: bool = False
) -> bool:
    if kind == "hermes":
        info = await document(client, "v1/capabilities")
        if run:
            run.stoppable = info.get("endpoints", {}).get("run_stop") == {
                "method": "POST",
                "path": "/v1/runs/{run_id}/stop",
            }
        return hermes.supports(info)
    if kind == "a2a":
        info = await document(client, "/.well-known/agent-card.json")
        if attachment and "text/plain" not in info.get("defaultInputModes", []):
            return False
        if run:
            run.stoppable = True
        return a2a.supports(info, str(client.base_url))
    if run:
        run.stoppable = True
    return dify.supports(await document(client, "info"), kind)


async def cancel(client: httpx.AsyncClient, kind: str, run: Run) -> bool:
    remote = identifier(run.remote_id)
    if kind == "hermes":
        result = await document(client, f"v1/runs/{remote}/stop", {})
        return result.get("run_id") == remote and result.get("status") == "cancelled"
    if kind == "a2a":
        result = await document(client, f"tasks/{remote}:cancel", {})
        return result.get("id") == remote and result["status"]["state"] == "TASK_STATE_CANCELED"
    path = "workflows/tasks" if kind == "workflow" else "chat-messages"
    await document(client, f"{path}/{remote}/stop", {"user": run.actor or run.operation})
    return False
