from typing import Any


def supports(info: dict[str, Any]) -> bool:
    endpoints = info.get("endpoints", {})
    return (
        info.get("features", {}).get("run_submission") is True
        and endpoints.get("runs") == {"method": "POST", "path": "/v1/runs"}
        and endpoints.get("run_status") == {"method": "GET", "path": "/v1/runs/{run_id}"}
    )
