import asyncio
from typing import Any

import httpx

from .wire import Rejected, Run, document, event_documents, identifier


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
    # A dedicated gateway routes the profile. Never submit a client-chosen profile.
    reported = info.get("profile", info.get("profile_name"))
    if run and run.profile and reported is not None and run.profile != reported:
        return False
    if run:
        if features.get("session_continuity_header") != "X-Hermes-Session-Id":
            run.session = None
        run.stream_events = features.get("run_events_sse") is True and endpoints.get(
            "run_events"
        ) == {"method": "GET", "path": "/v1/runs/{run_id}/events"}
        run.tool_progress = features.get("tool_progress_events") is True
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


async def _watch(client: httpx.AsyncClient, remote: str, run: Run) -> None:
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
            async for event in event_documents(response):
                if event.get("run_id") != remote:
                    raise ValueError("Unexpected run event")
                if "session_id" in event and not _matches(event, run):
                    raise ValueError("Unexpected event session")
                kind = event.get("event")
                if (
                    run.tool_progress
                    and run.on_progress
                    and kind in ("tool.started", "tool.completed")
                ):
                    await run.on_progress({"event": kind})
                if event.get("pending_steer"):
                    raise ValueError("Undelivered steer input")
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
    if response.get("session_id", session) != session:
        raise ValueError("Unexpected submission session")
    if run.on_progress:
        await run.on_progress({"event": "run.waiting"})
    if run.stream_events:
        await _watch(client, remote, run)
    while True:
        output = await query(client, run)
        if output is not None:
            return output
        await asyncio.sleep(1)


async def query(client: httpx.AsyncClient, run: Run) -> str | None:
    remote = identifier(run.remote_id)
    session = identifier(run.session or run.operation)
    status = await document(client, f"v1/runs/{remote}")
    if not _matches(status, run):
        raise ValueError("Unexpected run or session")
    if status.get("pending_steer") or status.get("pending_controls"):
        raise ValueError("Unresolved remote input")
    if status["status"] == "completed":
        output = status["output"]
        if not isinstance(output, str):
            raise ValueError("Invalid output")
        run.session = session
        return output
    if status["status"] in ("cancelled", "failed", "interrupted"):
        raise Rejected
    if status["status"] not in ("queued", "running"):
        raise ValueError("Unrecognized remote state")
    return None
