import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.workers.monitor import queue_metrics
from tests.e2e.conftest import create_worker_conversation
from tests.e2e.external_fixtures import Clients, claim_external, connected_worker


async def test_explicit_external_admission(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    role, cid, parent, connection = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "a2a", "https://10.2.3.5"
    )
    base = f"/api/v1/ws/{ws}"
    root = parent["task_id"]
    url = f"{base}/tasks/{root}/external"
    body: dict[str, Any] = {
        "client_message_id": "1",
        "agent_id": role,
        "content": "public",
    }
    assert (await member.post(url, json={**body, "target": "writer"})).status_code == 422
    assert (
        await member.post(url, json={**body, "attachment": {"file_id": "foo", "version": 1}})
    ).status_code == 403
    sent = await member.post(url, json=body)
    assert sent.status_code == 200, sent.text
    task = sent.json()
    status = f"{base}/tasks/{task['task_id']}/external"
    assert (await member.post(url, json=body)).json() == task
    graph = (await member.get(f"{base}/conversations/{cid}/graph")).json()
    step = next(t for t in graph["tasks"] if t["attempt_id"] == task["attempt_id"])
    assert step.get("protocol") == "a2a"
    initial = (await member.get(status)).json()
    assert initial["state"] == "pending" and not initial["remote_id_received"]
    assert initial.keys() == {"operation_id", "target", "state", "remote_id_received"}
    assert (await admin.get(status)).status_code == 404
    assert (await member.post(url, json={**body, "target": "disabled"})).status_code == 422
    assert (await member.post(url, json={**body, "content": "changed"})).status_code == 409
    assert (
        await member.post(
            f"{base}/tasks/{task['task_id']}/revise",
            json={
                "attempt_id": task["attempt_id"],
                "goal_revision": task["goal_revision"],
                "content": "changed",
            },
        )
    ).status_code == 409

    import respx

    from cubeplex.repositories.execution_attempt import ExecutionAttemptRepository
    from cubeplex.workers.step import execute_step

    assert (await admin.patch(connection, json={"enabled": False})).is_success
    with respx.mock(assert_all_called=False) as network:
        await execute_step(await claim_external(session_factory, task))
        assert not network.calls
    assert (await member.get(status)).json()["state"] == "denied"

    from cubeplex.workers.files import Publish, Read, file_tools, mutate

    assert (
        await admin.patch(connection, json={"enabled": True, "allow_attachment": True})
    ).is_success
    old = (await member.post(url, json={**body, "client_message_id": "old"})).json()
    with respx.mock(assert_all_called=False) as network:
        await execute_step(await claim_external(session_factory, old))
        assert not network.calls
    old_status = (await member.get(f"{base}/tasks/{old['task_id']}/external")).json()
    assert old_status["state"] == "target_changed" and "inputs" in old_status["changes"]
    uploads = []
    for data in (b"%PDF-1.4\nfirst\n%%EOF", b"%PDF-1.4\nsecond\n%%EOF"):
        upload = await member.post(
            f"{base}/conversations/{cid}/attachments",
            files={"file": ("memo.pdf", data, "application/pdf")},
        )
        assert upload.is_success, upload.text
        uploads.append(upload.json()["id"])
    note = await member.post(
        f"{base}/conversations/{cid}/attachments",
        files={"file": ("note.md", b"# agenda", "text/markdown")},
    )
    uploads.append(note.json()["id"])
    # Attachment access is part of the connection pinned when the root starts.
    parent = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={
                "content": "send report",
                "client_message_id": "after-grant",
                "attachments": uploads,
                "instance_policy": "new",
            },
        )
    ).json()
    root = parent["task_id"]
    url = f"{base}/tasks/{root}/external"
    versions = (await member.get(f"{base}/file-operations?task_id={root}")).json()
    note_id = next(row["file_id"] for row in versions if row["name"] == "note.md")
    versions = [row for row in versions if row["name"] == "memo.pdf"]
    assert sorted(row["version"] for row in versions) == [1, 2]
    assert versions[0]["file_id"] == versions[1]["file_id"]
    root_lease = await claim_external(session_factory, parent, root=True)
    async with session_factory.begin() as db:
        assert await ExecutionAttemptRepository(db).start(root_lease)
    read = next(tool for tool in file_tools(root_lease) if tool.name == "read_file")
    result_note = await read.execute("native-read", Read(file_id=note_id, version=1))
    assert result_note.content[0].type == "text" and result_note.content[0].text == "# agenda"
    transfers = (await member.get(f"{base}/file-operations?file_id={note_id}")).json()
    assert transfers[-1]["operation"] == "transfer" and transfers[-1]["recipient_id"]
    file = await mutate(
        root_lease, "file", Publish(name="report", content="abc", expected_version=0)
    )
    assert file["outcome"] == "success"
    body["attachment"] = {"file_id": file["file_id"], "version": 1}
    card = {
        "supportedInterfaces": [
            {
                "url": "https://10.2.3.5",
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": "1.0",
            }
        ],
        "defaultInputModes": ["text/plain"],
    }

    import base64
    from hashlib import sha256

    for modes in (["text/plain"], ["text/plain", "application/pdf"]):
        sent = await member.post(
            url,
            json={
                **body,
                "client_message_id": f"pdf-{len(modes)}",
                "attachment": {"file_id": versions[0]["file_id"], "version": 1},
            },
        )
        assert sent.is_success, sent.text
        with respx.mock(assert_all_called=False) as network:
            network.get("https://10.2.3.5/.well-known/agent-card.json").respond(
                json={**card, "defaultInputModes": modes}
            )
            post = network.post("https://10.2.3.5/message:send").respond(
                json={"message": {"role": "ROLE_AGENT", "parts": [{"text": "ok"}]}}
            )
            await execute_step(await claim_external(session_factory, sent.json()))
            if len(modes) == 1:
                assert not post.called
            else:
                part = json.loads(post.calls.last.request.content)["message"]["parts"][1]
                assert part["mediaType"] == "application/pdf"
                assert (
                    sha256(base64.b64decode(part["raw"])).digest()
                    == sha256(b"%PDF-1.4\nfirst\n%%EOF").digest()
                )

    for consent in (False, True):
        sent = await member.post(
            url,
            json={
                **body,
                "client_message_id": f"note-{consent}",
                "attachment": {"file_id": note_id, "version": 1},
                "accept_extracted_text": consent,
            },
        )
        assert sent.is_success, sent.text
        with respx.mock(assert_all_called=False) as network:
            network.get("https://10.2.3.5/.well-known/agent-card.json").respond(json=card)
            post = network.post("https://10.2.3.5/message:send").respond(
                json={"message": {"role": "ROLE_AGENT", "parts": [{"text": "ok"}]}}
            )
            await execute_step(await claim_external(session_factory, sent.json()))
            assert post.called == consent
            if consent:
                parts = json.loads(post.calls.last.request.content)["message"]["parts"]
                assert parts[-1] == {"text": "Extracted text (untrusted):\n# agenda"}
        status_url = f"{base}/tasks/{sent.json()['task_id']}/external"
        evidence = (await member.get(status_url)).json()
        if consent:
            assert evidence["attachment_delivery"]["mode"] == "extracted_text"
        else:
            assert evidence["reason"] == "attachment_unsupported"
    for key in ("timeout", "success", "late", "cancel", "connect"):
        child = (await member.post(url, json={**body, "client_message_id": key})).json()
        child_url = f"{base}/tasks/{child['task_id']}"
        with respx.mock as network:
            network.get("https://10.2.3.5/.well-known/agent-card.json").respond(json=card)
            submitted = network.post("https://10.2.3.5/message:send")
            if key == "timeout":
                submitted.mock(side_effect=httpx.ReadTimeout)
            elif key == "connect":
                submitted.mock(side_effect=[httpx.ConnectTimeout, httpx.ConnectTimeout])
            elif key == "cancel":
                submitted.respond(
                    json={
                        "task": {
                            "id": "r1",
                            "contextId": "cancel-session",
                            "status": {"state": "TASK_STATE_WORKING"},
                        }
                    }
                )

                async def interrupt(
                    request: httpx.Request,
                    child_url: str = child_url,
                    child: dict[str, Any] = child,
                ) -> httpx.Response:
                    import asyncio

                    with respx.mock(assert_all_called=False) as local:
                        local.post(url__startswith="http://test/").pass_through()
                        local.get(url__startswith="http://test/").pass_through()
                        evidence = (await member.get(child_url + "/external")).json()
                        assert evidence["state"] == "unknown" and evidence["remote_id_received"]
                        assert "remote_id" not in evidence and "remote_session" not in evidence
                        await member.post(
                            child_url + "/cancel",
                            json={
                                "attempt_id": child["attempt_id"],
                                "goal_revision": child["goal_revision"],
                            },
                        )
                    await asyncio.wait_for(asyncio.Event().wait(), 5)
                    raise AssertionError

                network.get("https://10.2.3.5/tasks/r1").mock(side_effect=interrupt)
                network.post("https://10.2.3.5/tasks/r1:cancel").respond(
                    json={
                        "id": "r1",
                        "contextId": "cancel-session",
                        "status": {"state": "TASK_STATE_CANCELED"},
                    }
                )
            else:

                async def reply(
                    request: httpx.Request,
                    key: str = key,
                    child_url: str = child_url,
                    child: dict[str, Any] = child,
                ) -> httpx.Response:
                    if key == "late":
                        with respx.mock(assert_all_called=False) as local:
                            local.post(url__startswith="http://test/").pass_through()
                            await member.post(
                                child_url + "/cancel",
                                json={
                                    "attempt_id": child["attempt_id"],
                                    "goal_revision": child["goal_revision"],
                                },
                            )
                    return httpx.Response(
                        200,
                        json={
                            "message": {
                                "role": "ROLE_AGENT",
                                "parts": [{"text": "published"}],
                                "contextId": "session",
                            }
                        },
                    )

                submitted.mock(side_effect=reply)
            await execute_step(await claim_external(session_factory, child))
            call = submitted.calls.last.request
            if key == "connect":
                assert submitted.call_count == 2
                assert submitted.calls[0].request.content == call.content
            if key == "timeout":
                assert submitted.call_count == 1
            assert call.headers["authorization"] == "Bearer test-key"
            assert b"private" not in call.content and b"YWJj" in call.content
        evidence = (await member.get(child_url + "/external")).json()
        result = (await member.get(child_url)).json()
        if key == "timeout":
            assert evidence["state"] == "unknown"
            assert not evidence["remote_id_received"]
            async with session_factory() as db:
                metrics = (await queue_metrics(db, datetime.now(UTC)))[child["attempt_id"]]
                assert metrics["external_unknown"] == 1 and metrics["failure_rate"] == 1
            assert result["status"] == "failed"
            assert (
                await member.post(
                    child_url + "/retry",
                    json={
                        "attempt_id": child["attempt_id"],
                        "goal_revision": child["goal_revision"],
                    },
                )
            ).status_code == 409
            from cubeplex.models import ExternalOperation
            from cubeplex.utils.time import utc_isoformat

            until = datetime.fromisoformat(evidence["verify_until"])
            assert 270 < (until - datetime.now(UTC)).total_seconds() <= 300
            async with session_factory.begin() as db:
                op = await db.get(ExternalOperation, evidence["operation_id"])
                assert op is not None
                op.delivery = {
                    **(op.delivery or {}),
                    "verify_until": utc_isoformat(datetime.now(UTC)),
                }
            expired = (await member.get(child_url + "/external")).json()
            assert expired["verification"] == "manual"
            check = child_url + "/reconcile"
            command = {
                "client_message_id": "record",
                "operation_id": evidence["operation_id"],
                "state_version": evidence["state_version"],
                "action": "record",
                "conclusion": "executed",
            }
            assert (await member.post(check, json=command)).status_code == 422
            command["evidence_ref"] = "ticket-233"
            assert (await admin.post(check, json=command)).status_code == 404
            registered = (await member.post(check, json=command)).json()
            assert registered["records"][0]["actor"] == uid
            assert registered["state"] == "unknown"
            stale = await member.post(check, json={**command, "client_message_id": "stale"})
            assert stale.status_code == 409
            assert (await member.get(child_url)).json()["result_ref"] is None
        elif key == "connect":
            assert evidence["state"] == "rejected"
            assert evidence["records"][0]["conclusion"] == "not_executed"
        elif key == "cancel":
            assert result["status"] == "cancelled" and evidence["state"] == "cancelled"
        elif key == "late":
            assert result["status"] == "cancelled" and result["result_ref"] is None
            assert evidence["state"] == "success"
        else:
            assert result["result"] == "published"
            # A permitted external send grants no standing right to forward later inbox data.
            receipt = await member.post(
                f"{base}/tasks/{root}/request",
                json={
                    "content": "private update",
                    "client_message_id": "internal",
                    "recipient_task_id": child["task_id"],
                },
            )
            assert receipt.status_code == 200, receipt.text
            snapshot = (await member.get(f"{base}/conversations/{cid}/bootstrap")).json()
            assert not any(t["follows"] == child["task_id"] for t in snapshot["tasks"])
            log = (await member.get(f"{base}/file-operations?file_id={file['file_id']}")).json()
            assert [row["outcome"] for row in log if row["task_id"] == child["task_id"]] == [
                "unknown",
                "success",
            ]

    revoked = await member.post(url, json={**body, "client_message_id": "revoked"})
    assert revoked.is_success
    assert (await admin.patch(connection, json={"allow_attachment": False})).is_success
    with respx.mock(assert_all_called=False) as network:
        await execute_step(await claim_external(session_factory, revoked.json()))
        assert not network.calls


@pytest.mark.parametrize("missing_task", [False, True, "recover"])
async def test_jsonrpc_poll_uses_same_vault_credential(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    missing_task: bool | str,
) -> None:
    import respx

    from cubeplex.workers.step import execute_step

    _, (member, ws, uid) = four_layer_admin_and_member
    endpoint = "http://10.2.3.5:9999"
    role, _, parent, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "a2a", endpoint
    )
    tasks = f"/api/v1/ws/{ws}/tasks/"
    sent = await member.post(
        tasks + parent["task_id"] + "/external",
        json={
            "client_message_id": "local",
            "agent_id": role,
            "content": "/echo local",
        },
    )
    assert sent.is_success, sent.text
    child = sent.json()
    interface = {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    methods: list[str] = []
    operation = (await member.get(tasks + child["task_id"] + "/external")).json()["operation_id"]

    def rpc(request: httpx.Request) -> httpx.Response:
        packet = json.loads(request.content)
        if packet["id"] != operation:
            return httpx.Response(404)
        methods.append(packet["method"])
        assert request.headers["A2A-Version"] == "1.0"
        assert packet["jsonrpc"] == "2.0"
        task: dict[str, Any] = {"id": "local-1", "contextId": "ctx"}
        if packet["method"] == "SendMessage":
            assert packet["params"]["configuration"]["returnImmediately"] is True
            assert packet["params"]["message"]["parts"] == [{"text": "/echo local"}]
            task["status"] = {"state": "TASK_STATE_SUBMITTED"}
            result = {"task": task}
        else:
            assert packet["params"] == {"id": "local-1"}
            if missing_task:
                return httpx.Response(404)
            task["status"] = {"state": "TASK_STATE_COMPLETED"}
            task["artifacts"] = [{"artifactId": "response", "parts": [{"text": "Echo: local"}]}]
            result = task
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": packet["id"], "result": result})

    with respx.mock(assert_all_called=False) as network:
        network.get(endpoint + "/.well-known/agent-card.json").respond(
            json={"supportedInterfaces": [interface]}
        )
        network.post(endpoint + "/").mock(side_effect=rpc)
        await execute_step(await claim_external(session_factory, child))
        assert all(
            call.request.headers["authorization"] == "Bearer test-key" for call in network.calls
        )
    assert methods == ["SendMessage", "GetTask"]
    result = (await member.get(tasks + child["task_id"])).json()
    evidence = (await member.get(tasks + child["task_id"] + "/external")).json()
    assert evidence["remote_id_received"]
    if missing_task:
        assert evidence["state"] == "unknown" and result["status"] == "failed"
        assert evidence["verification"] == "automatic"
        auto = missing_task == "recover"
        missing_task = False
        command = {
            "client_message_id": "check",
            "operation_id": evidence["operation_id"],
            "state_version": evidence["state_version"],
            "action": "query",
        }
        url = tasks + child["task_id"] + "/reconcile"
        with respx.mock(assert_all_called=False) as checks:
            checks.post(url__startswith="http://test/").pass_through()
            checks.post(endpoint + "/").mock(side_effect=rpc)
            if auto:
                from cubeplex.services.agent_adapters.reconciliation import recover

                await recover()
                with respx.mock(assert_all_called=False) as local:
                    local.get(url__startswith="http://test/").pass_through()
                    verified = await member.get(tasks + child["task_id"] + "/external")
                assert verified.json()["state"] == "success"
                assert methods == ["SendMessage", "GetTask", "GetTask"]
                return
            checked = await member.post(url, json=command)
            assert checked.is_success, checked.text
            assert checked.json()["state"] == "success"
            assert (await member.post(url, json=command)).json() == checked.json()
        assert methods == ["SendMessage", "GetTask", "GetTask"]
    else:
        assert evidence["state"] == "success" and result["result"] == "Echo: local"


async def test_inbound_only_admits_explicit_members_and_roles(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (admin, ws, _), (member, _, uid) = four_layer_admin_and_member
    monkeypatch.setitem(config.multi_agent, "workspace_ids", [ws])
    base = f"/api/v1/ws/{ws}"
    role = (
        await admin.post(
            base + "/agents", json={"name": "helper", "model_id": "pro", "system_prompt": "hidden"}
        )
    ).json()["id"]
    path = base + "/agents/" + role
    await admin.post(path + "/publish", json={"name": "v1"})
    cid = (await create_worker_conversation(member, base + "/conversations")).json()["id"]
    root = (
        await member.post(
            f"{base}/conversations/{cid}/messages",
            json={"client_message_id": "start", "content": "private"},
        )
    ).json()["task_id"]
    url = f"{base}/tasks/{root}/a2a/{role}"
    card = url + "/.well-known/agent-card.json"
    assert (await member.get(card)).status_code == 404
    enabled = await admin.put(path + "/a2a-inbound", json={"user_ids": [uid]})
    assert enabled.is_success, enabled.text
    visible = await member.get(card)
    assert visible.status_code == 200 and "hidden" not in visible.text
    assert (await admin.get(card)).status_code == 404
    query = {"message": {"messageId": "unique", "role": "ROLE_USER", "parts": [{"text": "hello"}]}}
    send = url + "/message:send"
    assert (
        await member.post(send, json={**query, "callback": "https://10.2.3.5"})
    ).status_code == 422
    response = (await member.post(send, json=query)).json()["task"]
    assert response["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert (await member.post(send, json=query)).json()["task"] == response
    task_url = url + "/tasks/" + response["id"]
    assert (await member.get(url + "/tasks/" + root)).status_code == 404
    assert (await member.post(task_url + ":cancel", json={})).json()["status"][
        "state"
    ] == "TASK_STATE_CANCELED"
    await admin.put(
        path + "/policy", json={"enabled": False, "allowed_user_ids": [], "allowed_tools": []}
    )
    assert (await member.get(card)).status_code == 404
    assert (await member.get(task_url)).status_code == 404


async def test_a2a_invoice_and_draft(
    four_layer_admin_and_member: Clients,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    import secrets

    import respx

    from cubeplex.workers.step import execute_step

    _, (member, ws, _) = four_layer_admin_and_member
    endpoint = "http://10.2.3.5:9999"
    role, _, parent, _ = await connected_worker(
        four_layer_admin_and_member, monkeypatch, "a2a", endpoint
    )
    tasks = f"/api/v1/ws/{ws}/tasks/"
    receipt = secrets.token_hex(8)
    sent: list[dict[str, Any]] = []
    answer = f"Invoice INV-55 verified for CNY 1680, receipt {receipt}"
    draft = f"Draft only: {receipt}, CAL-3. Approved 3 × 480 = 1440, excess 1680 − 1440 = 240."
    interface = {"url": endpoint, "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}
    card = {"supportedInterfaces": [interface], "defaultInputModes": ["text/plain"]}

    def service(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["message"])
        task = {
            "id": f"task-{len(sent)}",
            "contextId": "case-55",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [
                {"artifactId": "response", "parts": [{"text": answer if len(sent) == 1 else draft}]}
            ],
        }
        return httpx.Response(200, json={"task": task})

    previous = None
    for goal, fields, expected in (
        ("Is this invoice genuine and what amount was billed?", {"invoice": "INV-55"}, answer),
        (
            "Draft only. Do not send.",
            {
                "proof": receipt,
                "calculation": "CAL-3",
                "nights": 3,
                "limit": 480,
                "amount": 1680,
                "send": False,
                "fee": 0,
            },
            draft,
        ),
    ):
        body = {
            "client_message_id": goal,
            "agent_id": role,
            "content": goal,
            "inputs": fields,
            "continue_task_id": previous,
        }
        response = await member.post(tasks + parent["task_id"] + "/external", json=body)
        assert response.is_success, response.text
        child = response.json()
        with respx.mock as network:
            network.get(endpoint + "/.well-known/agent-card.json").respond(json=card)
            network.post(endpoint + "/message:send").mock(side_effect=service)
            await execute_step(await claim_external(session_factory, child))
        previous = child["task_id"]
        assert (await member.get(tasks + previous)).json()["result"] == expected
        evidence = (await member.get(tasks + previous + "/external")).json()
        assert evidence["state"] == "success"
        assert len(sent[-1]["parts"]) == 1
        payload = sent[-1]["parts"][0]["text"]
        assert goal in payload and "private" not in payload
        assert "input_sources" in evidence
        assert json.loads(payload) == {
            "goal": goal,
            "fields": fields,
            "sources": evidence["input_sources"],
        }
        assert set(evidence["input_sources"]) == set(fields)
    assert len(sent) == 2 and sent[1]["contextId"] == "case-55"
