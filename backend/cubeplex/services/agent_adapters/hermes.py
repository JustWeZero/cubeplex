import asyncio
from typing import Any

import httpx

from .wire import Rejected, Run, document, identifier


def supports(info: dict[str, Any]) -> bool:
    endpoints = info.get("endpoints", {})
    return (
        info.get("features", {}).get("run_submission") is True
        and endpoints.get("runs") == {"method": "POST", "path": "/v1/runs"}
        and endpoints.get("run_status") == {"method": "GET", "path": "/v1/runs/{run_id}"}
    )


async def execute(client: httpx.AsyncClient, run: Run) -> str:
    session = run.session or run.operation
    response = await document(client, "v1/runs", {"input": run.text, "session_id": session})
    run.remote_id = identifier(response["run_id"])
    while True:
        status = await document(client, f"v1/runs/{run.remote_id}")
        if status["run_id"] != run.remote_id:
            raise ValueError("Unexpected run")
        if status["status"] == "completed":
            run.session = identifier(status.get("session_id") or session)
            output = status["output"]
            if not isinstance(output, str):
                raise ValueError("Invalid output")
            return output
        if status["status"] in ("cancelled", "failed", "interrupted"):
            raise Rejected
        if status["status"] not in ("queued", "running"):
            raise ValueError("Unrecognized remote state")
        await asyncio.sleep(1)
