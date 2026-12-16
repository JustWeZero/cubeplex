"""Public API documentation must work behind a proxy without internet access."""

import re

import httpx
import pytest

from cubeplex.api.app import create_app


@pytest.mark.parametrize("prefix", ["", "/intranet"])
async def test_api_docs_serve_all_dependencies_under_the_proxy_prefix(prefix: str) -> None:
    transport = httpx.ASGITransport(app=create_app(), root_path=prefix)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for page in ("/docs", "/redoc"):
            response = await client.get(prefix + page)
            assert response.status_code == 200
            assert f"{prefix}/openapi.json" in response.text
            assets = re.findall(r'(?:src|href)="([^"]+)"', response.text)
            assert any(url.endswith(".js") for url in assets)
            for url in assets:
                assert url.startswith(prefix + "/") and not url.startswith("//")
                asset = await client.get(url)
                assert asset.status_code == 200
                assert "text/html" not in asset.headers["content-type"]
            if page == "/docs":
                assert '"validatorUrl": null' in response.text
                redirect_url = f"{prefix}/docs/oauth2-redirect"
                assert redirect_url in response.text
                assert (await client.get(redirect_url)).status_code == 200
            else:
                logo = await client.get(prefix + "/redoc/logo-mini.svg")
                assert logo.headers["content-type"] == "image/svg+xml"

        schema = (await client.get(prefix + "/openapi.json")).json()
        assert "/health/live" in schema["paths"]
        assert "/docs" not in schema["paths"]
