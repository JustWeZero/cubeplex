import json
from uuid import uuid4

import httpx
import pytest
import respx

from tests.e2e.external_fixtures import Clients


@pytest.mark.parametrize("org", [True, False])
async def test_trial_uses_checked_draft_and_private_session(
    four_layer_admin_and_member: Clients, org: bool
) -> None:
    (admin, ws, _), (member, _, _) = four_layer_admin_and_member
    path = "/api/v1/admin/agents" if org else f"/api/v1/ws/{ws}/external-workers"
    endpoint = "http://10.2.3.4/v1"
    body = {"name": "Ask", "protocol": "agent", "endpoint": endpoint, "api_key": "live-key"}
    item = path + "/" + (await admin.post(path, json=body)).json()["id"]
    trial = item + "/agent-trial"
    with respx.mock as network:
        network.route(url__startswith="http://test/").pass_through()
        info = network.get(endpoint + "/info").respond(json={"mode": "agent"})
        network.get(endpoint + "/parameters").respond(
            json={
                "user_input_form": [{"text-input": {"variable": "region", "required": True}}],
                "file_upload": {
                    "enabled": True,
                    "allowed_file_types": ["document"],
                    "allowed_file_upload_methods": ["local_file"],
                    "number_limits": 1,
                },
            }
        )
        await admin.post(item + "/check")
        assert (await admin.post(item + "/publish")).is_success
        await admin.put(item + "/draft", json={**body, "api_key": "draft-key"})
        version = (await admin.post(item + "/check")).json()["draft_version"]
        upload = network.post(endpoint + "/files/upload").respond(json={"id": "file1"})
        chat = network.post(endpoint + "/chat-messages").respond(
            headers={"content-type": "text/event-stream"},
            text='data: {"event":"agent_thought","tool_activity":{"id":"t","tool_name":"lookup",'
            '"status":"failed","error":"private"}}\n\ndata: {"event":"agent_message","answer":"yes"}'
            '\n\ndata: {"event":"message_end","conversation_id":"remote"}\n\n',
        )
        payload = {
            "turn": str(uuid4()),
            "version": version,
            "query": "hello",
            "inputs": {"region": "EU"},
            "confirmed": True,
        }
        data = {"payload": json.dumps(payload)}
        unconfirmed = {"payload": json.dumps({**payload, "confirmed": False})}
        assert (await admin.post(trial, data=unconfirmed)).status_code == 422
        assert (await member.post(trial, data=data)).status_code == 403
        assert (await member.post(trial + "/" + str(payload["turn"]) + "/stop")).status_code == 403
        response = await admin.post(trial, data=data, files={"files": ("a.txt", b"hello")})
        assert response.is_success, response.text
        events = [json.loads(line) for line in response.text.splitlines()]
        assert events[-1]["answer"] == "yes" and events[0]["name"] == "lookup"
        assert all(x not in response.text for x in ("private", "draft-key", "remote"))
        first = json.loads(chat.calls.last.request.content)
        assert "conversation_id" not in first and first["files"][0]["upload_file_id"] == "file1"
        assert upload.calls.last.request.headers["authorization"] == "Bearer draft-key"
        payload.update(turn=str(uuid4()), inputs={}, continuation=events[-1]["continuation"])
        data = {"payload": json.dumps(payload)}
        assert (await admin.post(trial, data=data)).is_success
        second = json.loads(chat.calls.last.request.content)
        assert second["conversation_id"] == "remote" and second["user"] == first["user"]
        assert second["inputs"] == {"region": "EU"} and "files" not in second
        assert chat.calls.last.request.headers["authorization"] == "Bearer draft-key"
        assert (await admin.post(trial, data=data)).status_code == 409
        info.respond(json={"mode": "advanced-chat"})
        other = {
            "payload": json.dumps(
                {**payload, "turn": str(uuid4()), "continuation": None, "inputs": {"region": "EU"}}
            )
        }
        rejected = await admin.post(trial, data=other, files={"files": ("a.txt", b"hello")})
        assert rejected.json() == {"error": "unknown"}
        assert upload.call_count == 1 and chat.call_count == 2
        info.respond(json={"mode": "agent"})
        # Stop while the first task id is still in flight.
        turn = str(uuid4())

        async def delayed(request: httpx.Request) -> httpx.Response:
            response = await admin.post(trial + "/" + turn + "/stop")
            assert response.status_code == 204
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"event":"message_end","conversation_id":"other","task_id":"task1"}\n\n',
            )

        chat.mock(side_effect=delayed)
        stop = network.post(endpoint + "/chat-messages/task1/stop").respond(
            json={"result": "success"}
        )
        interrupted = {**payload, "turn": turn, "inputs": {"region": "EU"}, "continuation": None}
        result = await admin.post(trial, data={"payload": json.dumps(interrupted)})
        assert result.json() == {"error": "unknown"}
        actor = json.loads(chat.calls.last.request.content)["user"]
        assert actor != first["user"]
        assert json.loads(stop.calls.last.request.content) == {"user": actor}
        await admin.post(item + "/check")
        assert (await admin.post(trial, data=data)).status_code == 412
        assert chat.call_count == 3
