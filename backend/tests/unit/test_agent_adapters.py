import httpx
import pytest

from cubeplex.services.agent_adapters import probe


@pytest.mark.parametrize(
    ("kind", "path", "card"),
    [
        ("workflow", "/info", {"mode": "workflow"}),
        ("chatflow", "/info", {"mode": "advanced-chat"}),
        ("agent", "/info", {"mode": "agent-chat"}),
        (
            "hermes",
            "/v1/capabilities",
            {
                "features": {"run_submission": True},
                "endpoints": {
                    "runs": {"method": "POST", "path": "/v1/runs"},
                    "run_status": {"method": "GET", "path": "/v1/runs/{run_id}"},
                },
            },
        ),
        (
            "a2a",
            "/.well-known/agent-card.json",
            {
                "supportedInterfaces": [
                    {
                        "url": "https://service",
                        "protocolBinding": "HTTP+JSON",
                        "protocolVersion": "1.0",
                    }
                ]
            },
        ),
    ],
)
async def test_read_only_discovery(kind: str, path: str, card: dict[str, object]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == path and not request.content
        return httpx.Response(200, json=card)

    async with httpx.AsyncClient(
        base_url="https://service", transport=httpx.MockTransport(respond)
    ) as client:
        assert await probe(client, kind)
        card.clear()
        assert not await probe(client, kind)
