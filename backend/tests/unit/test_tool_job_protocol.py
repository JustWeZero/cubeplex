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
