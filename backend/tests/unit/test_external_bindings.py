import httpx
import pytest

from cubeplex.services.agent_adapters.network import checked_url
from cubeplex.services.agent_adapters.registry import Binding


def test_authenticated_service_keeps_its_grant_on_the_configured_endpoint() -> None:
    service = Binding(
        org_id="org",
        revision_id="revision",
        agent_id="writer",
        workspace_id="ws",
        user_ids=["member"],
        kind="hermes",
        credential_id="cred-writer",
        endpoint="https://service.example/v1",
        allow_attachment=False,
        settings={},
        value_revision=1,
    )
    for field in ("org_id", "workspace_id", "agent_id", "revision_id"):
        assert service.model_copy(update={field: "another"}).digest() != service.digest()
    assert service.model_copy(update={"user_ids": ["other"]}).digest() != service.digest()
    assert service.model_copy(update={"value_revision": 2}).digest() != service.digest()
    assert service.model_copy(update={"timeout_seconds": 30}).digest() == service.digest()
    assert service.permits(httpx.URL("https://service.example/v1/runs"))
    assert not service.permits(httpx.URL("https://other.example/v1/runs"))
    assert not service.permits(httpx.URL("https://service.example/v11/runs"))
    assert not service.permits(httpx.URL("http://service.example/v1/runs"))
    assert not service.permits(httpx.URL("https://service.example:8099/v1/runs"))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:9999",
        "https://127.0.0.1@service.example/",
        "http://10.0.0.1/?secret=example",
    ],
)
def test_connection_excludes_loopback_and_embedded_credentials(endpoint: str) -> None:
    with pytest.raises(ValueError):
        checked_url(endpoint)


async def test_exact_endpoint_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    from cubeplex.config import config
    from cubeplex.services.agent_adapters.network import connection_client

    local = "http://127.0.0.1:9999/api"
    public = "https://8.8.8.8/v1"
    forbidden = [
        "http://127.0.0.2:9999/api",
        "http://169.254.169.254/",
        "https://169.254.169.254/",
        "http://8.8.8.8/v1",
        "https://[::1]/",
    ]
    monkeypatch.setitem(config.multi_agent, "trusted_endpoints", [local, public, *forbidden])

    async def authorize(request: httpx.Request) -> None:
        raise AssertionError("unauthorized request reached credential hook")

    for endpoint in [local + "/", public]:
        async with await connection_client(endpoint, None, 3, authorize) as client:
            with pytest.raises(PermissionError):
                await client.get("%2e%2e/secret")
    for endpoint in [
        *forbidden,
        local + "/other",
        local.replace("9999", "9998"),
        local.replace("http:", "https:"),
        local + "/../api",
        public + "2",
    ]:
        with pytest.raises(ValueError):
            checked_url(endpoint)


async def test_trust_cannot_authorize_mixed_dns_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from cubeplex.config import config
    from cubeplex.services.agent_adapters.network import connection_client

    endpoint = "https://agent.example/v1"
    monkeypatch.setitem(config.multi_agent, "trusted_endpoints", [endpoint])

    async def authorize(request: httpx.Request) -> None:
        raise AssertionError("credentials must not be sent")

    for forbidden in ["127.0.0.1", "169.254.169.254", "fd00:ec2::254"]:
        records = [(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", forbidden)]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, answers=records, **kwargs: answers)
        with pytest.raises(PermissionError):
            await connection_client(endpoint, None, 3, authorize)
