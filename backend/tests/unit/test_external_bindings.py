import httpx
import pytest

from cubeplex.services.agent_adapters.network import checked_url
from cubeplex.services.agent_adapters.registry import Binding


def test_authenticated_service_keeps_its_grant_on_the_configured_endpoint() -> None:
    service = Binding(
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
