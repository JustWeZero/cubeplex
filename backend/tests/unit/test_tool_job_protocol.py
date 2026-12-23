"""Unsafe bindings must fail before a write can reach a connector."""

from typing import Any

import pytest

from cubeplex.services.tool_job_protocol import StartToolJob


def descriptor() -> dict[str, Any]:
    return {
        "version": 1,
        "submit": {"tool": "a", "args": {}, "remote_id": "/op/ticket"},
        "observe": {
            "tool": "b",
            "args": {"token": {"from": "submit", "pointer": "/op/ticket"}},
            "state": "/stage",
            "pending": ["queued"],
            "success": ["done"],
            "failure": ["bad"],
            "cancelled": ["aborted"],
        },
        "result": {"from": "observe", "pointer": "/payload"},
    }


@pytest.mark.parametrize(
    "invalid",
    [
        {"success": []},
        {"success": ["queued"]},
        {"state": "$.script()"},
        {"args": {"token": {"from": "other", "pointer": "/op/ticket"}}},
        {"args": {"token": {"from": "submit", "pointer": "/elsewhere"}}},
        {"args": {"token": {"script": "run()"}}},
        {"args": {"token": "https://example.com"}},
        {"tool": "start_tool_job"},
    ],
)
def test_reject_unsafe_binding(invalid: dict[str, Any]) -> None:
    data = descriptor()
    data["observe"].update(invalid)
    with pytest.raises(ValueError):
        StartToolJob.model_validate(data)


def test_reject_known_output_mismatch() -> None:
    from cubeplex.services.tool_job_protocol import preflight

    job = StartToolJob.model_validate(descriptor())
    catalog: dict[str, Any] = {
        "a": {
            "output_schema": {"properties": {"op": {"properties": {"ticket": {"type": "integer"}}}}}
        },
        "b": {"input_schema": {"properties": {"token": {"type": "string"}}}},
    }
    with pytest.raises(ValueError):
        preflight(job, catalog)


def test_json_pointer_and_mcp_fallback() -> None:
    from cubeplex.services.tool_job_protocol import mcp_data, pointer, resolve_args

    raw = {
        "content": [{"type": "text", "text": '{"id":"invalid"}'}],
        "structuredContent": {"a/b": [{"~id": 7}]},
    }
    assert pointer(mcp_data(raw), "/a~1b/0/~0id") == 7
    with pytest.raises(ValueError):
        mcp_data({**raw, "isError": True})
    with pytest.raises(ValueError):
        mcp_data({"content": raw["content"] * 2})
    assert resolve_args(
        {"id": {"from": "submit", "pointer": "/id"}, "other": {"literal": {"from": "x"}}},
        mcp_data({"content": raw["content"]}),
    ) == {"id": "invalid", "other": {"from": "x"}}


def test_status_requires_typed_match_and_readable_data() -> None:
    data = descriptor()
    data["observe"]["success"] = [1]
    job = StartToolJob.model_validate(data)
    assert job.classify({"stage": 1, "payload": 0}) == "ready"
    assert job.classify({"stage": 1}) == "needs_review"
    assert job.classify({"stage": True, "payload": 1}) == "needs_review"
    assert job.classify({"stage": "queued"}) == "tracking"
    assert job.classify({"stage": "bad"}) == "failed"
    assert job.classify({"stage": "aborted"}) == "cancelled"


def test_backoff_respects_provider_deadline_and_reduces_failure_traffic() -> None:
    from datetime import UTC, datetime

    from cubeplex.services.tool_job_monitor import delay, retry_after

    now = datetime(2026, 12, 23, tzinfo=UTC)
    assert retry_after("30", now) == 30
    assert retry_after("Wed, 23 Dec 2026 00:01:00 GMT", now) == 60
    assert retry_after("invalid", now) == 0
    assert delay(1, 0, 60) == 60
    assert delay(1, 0, 0) < delay(2, 0, 0) < delay(3, 0, 0)
    assert delay(1, 1, 0) < delay(1, 2, 0) < delay(1, 5, 0) == 300


async def test_page_cannot_move_between_jobs_workspaces_or_versions() -> None:
    from cryptography.fernet import Fernet

    from cubeplex.credentials.encryption import FernetBackend
    from cubeplex.models import ToolJob
    from cubeplex.services.tool_job_results import page

    backend = FernetBackend([Fernet.generate_key()])
    job = ToolJob(id="job1", workspace_id="ws1", org_id="org1", revision=2)
    content = {"evidence": "x" * 10000}
    cursor = (await page(job, content, None, backend))["next_cursor"]
    for change in ({"workspace_id": "ws2"}, {"id": "job2"}, {"revision": 3}):
        other = job.model_copy(update=change)
        assert await page(other, content, cursor, backend) == {"error": "invalid_cursor"}


def test_invalid_structured_data_never_falls_back_to_success_text() -> None:
    from cubeplex.services.tool_job_protocol import mcp_data

    valid = {"content": [{"type": "text", "text": '{"report":"looks valid"}'}]}
    schema = {
        "type": "object",
        "required": ["report"],
        "properties": {"report": {"type": "string"}},
    }
    with pytest.raises(ValueError):
        mcp_data({**valid, "isError": 0}, schema)
    for broken in (None, [], {"report": False}, {"other": 1}):
        with pytest.raises(ValueError):
            mcp_data({**valid, "structuredContent": broken}, schema)


async def test_submission_projection_is_stable_across_replay() -> None:
    from cubeloop.agent.types import AgentContext
    from cubeloop.providers.faux import faux_assistant_message, faux_tool_call

    from cubeplex.workers.context import JobHistory, replay_message

    args = descriptor()
    args["submit"]["args"] = {"value": "secret-input"}
    original = faux_assistant_message(
        faux_tool_call("start_tool_job", args, id="call"), stop_reason="tool_use"
    )
    history = JobHistory()
    ctx = AgentContext(system_prompt="", messages=[original])
    (live,) = await history.transform_context([original], ctx=ctx)
    saved = replay_message(original)
    (replayed,) = await history.transform_context([saved], ctx=ctx)
    assert live.model_dump_json() == saved.model_dump_json() == replayed.model_dump_json()
    assert "descriptor_hash" in live.model_dump_json()
    assert "secret-input" not in live.model_dump_json()
    assert "secret-input" in original.model_dump_json()
