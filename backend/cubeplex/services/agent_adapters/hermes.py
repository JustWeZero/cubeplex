import asyncio
import json
from typing import Any

import httpx

from .wire import Rejected, Run, document, identifier


def supports(info: dict[str, Any], run: Run | None = None) -> bool:
    auth, features, endpoints = info.get("auth"), info.get("features"), info.get("endpoints")
    if not (
        isinstance(auth, dict)
        and auth.get("type") == "bearer"
        and auth.get("required") is True
        and isinstance(features, dict)
        and features.get("run_submission") is True
        and features.get("run_status") is True
        and isinstance(endpoints, dict)
        and endpoints.get("runs") == {"method": "POST", "path": "/v1/runs"}
        and endpoints.get("run_status") == {"method": "GET", "path": "/v1/runs/{run_id}"}
    ):
        return False
    if run:
        run.stream_events = features.get("run_events_sse") is True and endpoints.get(
            "run_events"
        ) == {"method": "GET", "path": "/v1/runs/{run_id}/events"}
        run.stoppable = features.get("run_stop") is True and endpoints.get("run_stop") == {
            "method": "POST",
            "path": "/v1/runs/{run_id}/stop",
        }
        keys = features.get("runs_idempotency")
        run.idempotent = isinstance(keys, dict) and keys.get("supported") is True
    return True


def _matches(status: dict[str, Any], run: Run) -> bool:
    return status.get("run_id") == run.remote_id and status.get("session_id") == (
        run.session or run.operation
    )


async def cancel(client: httpx.AsyncClient, run: Run) -> bool:
    path = f"v1/runs/{identifier(run.remote_id)}"
    status = await document(client, f"{path}/stop", {})
    if status.get("run_id") != run.remote_id:
        return False
    # The worker bounds this handshake. A canonical run can still be running after /stop.
    while status.get("status") in ("stopping", "running", "queued"):
        await asyncio.sleep(0.2)
        status = await document(client, path)
        if not _matches(status, run):
            return False
    return status.get("status") == "cancelled" and _matches(status, run)


async def _watch(client: httpx.AsyncClient, remote: str) -> None:
    """Use the event stream to wait. Only the status document confirms session ownership."""
    try:
        async with client.stream(
            "GET",
            f"v1/runs/{remote}/events",
            headers={"Accept": "text/event-stream"},
            follow_redirects=False,
        ) as response:
            if response.status_code in (404, 410):
                return
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";")[0] != "text/event-stream":
                raise ValueError("Expected run events")
            pending = b""
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > 4194304:
                    return
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                for line in lines:
                    if not line.startswith(b"data:"):
                        continue
                    event = json.loads(line[5:])
                    if not isinstance(event, dict) or event.get("run_id") != remote:
                        raise ValueError("Unexpected run event")
                    if event.get("event") in (
                        "run.completed",
                        "run.cancelled",
                        "run.failed",
                        "run.interrupted",
                        "approval.request",
                        "clarify.request",
                    ):
                        return
    except httpx.TransportError:
        # A broken stream does not invalidate an already accepted run.
        return


async def execute(client: httpx.AsyncClient, run: Run) -> str:
    session = identifier(run.session or run.operation)
    headers = {"Idempotency-Key": identifier(run.operation)} if run.idempotent else None
    response = await document(
        client, "v1/runs", {"input": run.text, "session_id": session}, headers=headers
    )
    remote = await run.accept(response["run_id"])
    if run.stream_events:
        await _watch(client, remote)
    while True:
        status = await document(client, f"v1/runs/{remote}")
        if not _matches(status, run):
            raise ValueError("Unexpected run or session")
        if status["status"] == "completed":
            run.session = session
            output = status["output"]
            if not isinstance(output, str):
                raise ValueError("Invalid output")
            return output
        if status["status"] in ("cancelled", "failed", "interrupted"):
            raise Rejected
        if status["status"] not in ("queued", "running"):
            raise ValueError("Unrecognized remote state")
        await asyncio.sleep(1)
