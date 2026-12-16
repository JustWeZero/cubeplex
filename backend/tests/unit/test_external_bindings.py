import httpx
import pytest
from fastapi import HTTPException

from cubeplex.config import config
from cubeplex.services.agent_adapters.registry import resolve


def test_authenticated_service_keeps_its_grant_on_the_configured_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.multi_agent, "workspace_ids", ["ws"])
    target = {
        "agent_id": "writer",
        "workspace_id": "ws",
        "user_ids": ["member"],
        "kind": "hermes",
        "enabled": True,
        "credential_id": "cred-writer",
        "endpoint": "https://service.example/v1",
    }
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    service = resolve("writer", "ws", "member", "writer")
    assert service.timeout_seconds == 20
    # A queued call or continuation from before the loopback options were introduced.
    previous = "af84263c9174a94aa1cf910fc791e00346c0b8b6ac508ffbb2e912cd21d59778"
    assert service.digest() == previous
    assert service.model_copy(update={"timeout_seconds": 30}).digest() != previous
    assert service.model_copy(update={"allow_loopback_http": True}).digest() != previous
    assert service.permits(httpx.URL("https://service.example/v1/runs"))
    assert not service.permits(httpx.URL("https://other.example/v1/runs"))
    assert not service.permits(httpx.URL("https://service.example/v11/runs"))
    assert not service.permits(httpx.URL("http://service.example/v1/runs"))
    assert not service.permits(httpx.URL("https://service.example:8099/v1/runs"))

    target["endpoint"] = "http://[::1]:9999"
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    with pytest.raises(HTTPException):
        resolve("writer", "ws", "member", "writer")
    target["allow_loopback_http"] = True
    monkeypatch.setitem(config.multi_agent, "external", {"writer": target})
    assert resolve("writer", "ws", "member", "writer").credential_id == "cred-writer"


def test_loopback_http_and_anonymous_a2a_need_separate_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.multi_agent, "workspace_ids", ["ws"])
    endpoint = "http://127.0.0.1:9999/"
    target = {
        "enabled": True,
        "agent_id": "writer",
        "workspace_id": "ws",
        "user_ids": ["member"],
        "kind": "a2a",
        "endpoint": endpoint,
        "allow_loopback_http": True,
        "allow_anonymous": True,
        "timeout_seconds": 120,
    }
    monkeypatch.setitem(config.multi_agent, "external", {"local": target})
    local = resolve("local", "ws", "member", "writer")
    assert local.credential_id is None and local.timeout_seconds == 120
    with pytest.raises(HTTPException):
        resolve("local", "ws", "other", "writer")
    for changes in (
        {"allow_loopback_http": False},
        {"allow_anonymous": False},
        {"credential_id": "cred-existing"},
        {"kind": "hermes"},
        {"endpoint": "http://127.0.0.1.example/"},
        {"endpoint": "http://127.0.0.1@service.example/"},
        {"endpoint": "https://service.example/"},
        {"endpoint": endpoint + "?api_key=example"},
        {"timeout_seconds": 0},
    ):
        monkeypatch.setitem(config.multi_agent, "external", {"local": {**target, **changes}})
        with pytest.raises(HTTPException) as exc:
            resolve("local", "ws", "member", "writer")
        assert exc.value.status_code == 403
