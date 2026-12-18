"""Cutover at the API boundary leaves authorized work drainable."""

import pytest

from cubeplex.config import config
from cubeplex.models import ExecutionAttempt
from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
from cubeplex.workers.step import execute_step
from tests.e2e.test_superagents import Pair
from tests.e2e.test_superagents import chat_endpoint as chat_endpoint
from tests.e2e.test_superagents import model as model
from tests.e2e.test_supervisor_delivery import Sessions


async def test_trial_cutover(
    four_layer_admin_and_member: Pair,
    model: dict[str, str],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    path = f"/api/v1/ws/{ws}/superagents"
    draft = {"name": "Cutover", "system_prompt": "Respond", "model": model}
    profile = (await admin.post(path, json=draft)).json()
    trials = path + "/" + profile["id"] + "/trials"
    body = {"draft_version": 1, "client_message_id": "one", "content": "hello"}
    monkeypatch.setitem(config.multi_agent, "supervisor_ready", False)
    assert (await admin.post(trials, json=body)).status_code == 409
    monkeypatch.setitem(config.multi_agent, "supervisor_ready", True)
    receipt = (await admin.post(trials, json=body)).json()
    record = trials + "/" + receipt["trial_id"]
    async with session_factory() as db:
        attempt = await db.get(ExecutionAttempt, receipt["attempt_id"])
        assert attempt and attempt.queue == "flow.interactive"
    monkeypatch.setitem(config.multi_agent, "supervisor_ready", False)
    assert (await admin.post(trials, json=body)).json() == receipt
    next_goal = {**body, "client_message_id": "two"}
    assert (await admin.post(record + "/messages", json=next_goal)).status_code == 409
    async with session_factory.begin() as db:
        attempt = await db.get(ExecutionAttempt, receipt["attempt_id"])
        assert attempt
        # Isolate from unrelated workspaces without bypassing the protocol queue.
        attempt.queue = f"flow.{ws}"
        repo = ExecutionAttemptRepository(db)
        command = await repo.reserve(ws)
        assert command and command.attempt_id == attempt.id
        lease = await repo.claim(command)
        assert lease
    await execute_step(lease)
    history = (await admin.get(record)).json()
    assert history["tasks"][0]["status"] == "completed"
    assert history["tasks"][0]["usage"]["trial"]
    assert (await member.get(record)).status_code in (403, 404)
