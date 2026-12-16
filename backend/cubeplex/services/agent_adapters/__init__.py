"""Read-only provider discovery at a deployment-configured endpoint."""

import httpx

from . import a2a, dify, hermes
from .wire import Run, document, identifier


async def probe(
    client: httpx.AsyncClient, kind: str, run: Run | None = None, *, attachment: bool = False
) -> bool:
    if kind == "hermes":
        return not attachment and hermes.supports(await document(client, "v1/capabilities"), run)
    if kind == "a2a":
        info = await document(client, "/.well-known/agent-card.json")
        return a2a.supports(info, str(client.base_url), run, attachment=attachment)
    if attachment or not dify.supports(await document(client, "info"), kind):
        return False
    if run:
        if not dify.accepts_input(await document(client, "parameters"), kind, run):
            return False
        run.stoppable = True
    return True


async def cancel(client: httpx.AsyncClient, kind: str, run: Run) -> bool:
    if kind == "hermes":
        return await hermes.cancel(client, run)
    remote = identifier(run.remote_id)
    if kind == "a2a":
        return await a2a.cancel(client, run)
    path = "workflows/tasks" if kind == "workflow" else "chat-messages"
    await document(client, f"{path}/{remote}/stop", {"user": run.actor or run.operation})
    return False
