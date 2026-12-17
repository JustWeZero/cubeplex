from typing import Any

import pytest
from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_tool_call

from cubeplex.config import config
from cubeplex.workers.step import execute_step
from tests.e2e.conftest import create_worker_conversation, publish_test_worker
from tests.e2e.test_supervisor_delivery import Clients, Sessions, call, claim, tools_for


async def test_independent_goals(
    four_layer_admin_and_member: Clients,
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (_, ws, _), (member, _, _) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    worker = await publish_test_worker(ws)
    availability = await publish_test_worker(ws)
    created = await create_worker_conversation(member, base + "/conversations", autonomous=True)
    conv = base + "/conversations/" + created.json()["id"]

    async def start(goal: str) -> dict[str, Any]:
        sent = await member.post(
            conv + "/messages", json={"content": goal, "client_message_id": goal.replace(" ", "-")}
        )
        assert sent.is_success, sent.text
        return dict(sent.json())

    def provider(*args: Any, **kwargs: Any) -> FauxProvider:
        faux = FauxProvider(provider_id="test")

        def respond(*args: Any) -> Any:
            reply = responses.pop(0)
            return reply(*args) if callable(reply) else reply

        faux.set_responses([respond])
        return faux

    responses: list[Any] = [
        faux_assistant_message(
            faux_tool_call("ask_user", {"questions": [{"key": "city", "prompt": "City?"}]}),
            stop_reason="tool_use",
        ),
        faux_assistant_message("Four"),
    ]
    monkeypatch.setattr("cubeplex.llm.builder.build_provider", provider)
    first = await start("Book a hotel")
    await execute_step(await claim(session_factory, first["attempt_id"]))
    path = base + "/tasks/" + first["task_id"]
    waiting = (await member.get(path)).json()
    assert waiting["status"] == "waiting"
    other = await start("Two plus two")
    await execute_step(await claim(session_factory, other["attempt_id"]))
    done = (await member.get(base + "/tasks/" + other["task_id"])).json()
    assert done["result"] == "Four" and done["instance_id"] != waiting["instance_id"]
    (question,) = (await member.get(conv + "/bootstrap")).json()["pending_approvals"]
    assert question["task_id"] == first["task_id"]
    body = {
        "client_message_id": "city",
        "kind": "supplement",
        "content": "Paris",
        "goal_revision": 1,
        "attempt_id": first["attempt_id"],
    }
    added = await member.post(path + "/inputs", json=body)
    assert added.is_success, added.text
    current = added.json()
    assert current["goal_revision"] == 1 and current["task_id"] == first["task_id"]
    replay = await member.post(path + "/inputs", json=body)
    assert replay.json()["attempt_id"] == current["attempt_id"]
    conflict = await member.post(path + "/inputs", json={**body, "content": "Rome"})
    assert conflict.status_code == 409

    def delegate(messages: Any, *args: Any) -> Any:
        assert "Paris" in str(messages[-1])
        return faux_assistant_message(
            faux_tool_call("delegate_task", {"agent_id": worker, "content": "Hotels in Paris"}),
            stop_reason="tool_use",
        )

    responses.append(delegate)
    await execute_step(await claim(session_factory, current["attempt_id"]))
    graph = (await member.get(conv + "/graph")).json()
    (child,) = [t for t in graph["tasks"] if t["parent_task_id"] == first["task_id"]]
    assert child["goal"] == "Hotels in Paris"

    def quote(messages: Any, *args: Any) -> Any:
        assert "Hotels in Paris" in str(messages[-1])
        return faux_assistant_message("Paris rail station is nearby")

    responses.extend(
        [
            quote,
            faux_assistant_message(
                faux_tool_call(
                    "delegate_task", {"agent_id": availability, "content": "Check availability"}
                ),
                stop_reason="tool_use",
            ),
        ]
    )
    await execute_step(await claim(session_factory, child["attempt_id"]))
    completed = (await member.get(base + "/tasks/" + child["task_id"])).json()
    assert completed["result_ref"]
    resumed = (await member.get(path)).json()
    await execute_step(await claim(session_factory, resumed["attempt_id"]))
    graph = (await member.get(conv + "/graph")).json()
    (pending,) = [t for t in graph["tasks"] if t["goal"] == "Check availability"]
    change = {
        "client_message_id": "new",
        "kind": "change_goal",
        "content": "Book a train",
        "goal_revision": 1,
    }
    changed = await member.post(path + "/inputs", json=change)
    assert changed.is_success, changed.text
    assert changed.json()["goal_revision"] == 2
    status = (await member.get(base + "/tasks/" + pending["task_id"])).json()
    assert status["status"] == "cancelled"
    answer = {
        "attempt_id": question["attempt_id"],
        "question_id": question["question_id"],
        "version": question["version"],
        "answer_id": "old",
        "answers": {"city": "Rome"},
    }
    stale = await member.post(conv + f"/approvals/{question['approval_id']}/answers", json=answer)
    assert stale.status_code == 409
    assert (await member.get(path)).json()["goal"] == "Book a train"
    assert (await member.get(base + "/tasks/" + other["task_id"])).json() == done
    lease = await claim(session_factory, changed.json()["attempt_id"])
    tools = await tools_for(session_factory, member, lease)
    prior = await call(tools["read_task_result"], result_ref=completed["result_ref"])
    assert prior["untrusted_result"]["data"] == "Paris rail station is nearby"
    stale_input = await member.post(path + "/inputs", json={**body, "client_message_id": "late"})
    assert stale_input.status_code == 409
