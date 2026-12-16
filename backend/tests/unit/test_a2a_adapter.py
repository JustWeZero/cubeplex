from typing import Any

import httpx
import pytest

from cubeplex.services.agent_adapters import a2a
from cubeplex.services.agent_adapters.wire import Run


async def test_a2a_records_the_remote_operation_before_waiting_for_output() -> None:
    run = Run("question", "op")
    accepted: list[str] = []

    async def started(remote_id: str) -> None:
        accepted.append(remote_id)

    run.on_started = started

    def respond(request: httpx.Request) -> httpx.Response:
        task: dict[str, Any] = {"id": "remote", "contextId": "session"}
        if request.method == "POST":
            task["status"] = {"state": "TASK_STATE_SUBMITTED"}
            return httpx.Response(200, json={"task": task})
        assert accepted == ["remote"]
        task["status"] = {"state": "TASK_STATE_COMPLETED"}
        task["artifacts"] = [{"parts": [{"text": "published"}]}]
        return httpx.Response(200, json=task)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await a2a.execute(client, run) == "published"
        assert accepted == ["remote"]
        with pytest.raises(ValueError):
            await run.accept("another")
