"""Public API documentation must work behind a proxy without internet access."""

import json
import re
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from cubeplex.api.app import create_app
from cubeplex.cli import main


def _embedded_schema(html: str) -> object:
    embedded = re.search(r'<script id="openapi" type="application/json">(.*?)</script>', html, re.S)
    assert embedded
    return json.loads(embedded[1])


@pytest.mark.parametrize("prefix", ["", "/intranet"])
async def test_api_docs_serve_all_dependencies_under_the_proxy_prefix(prefix: str) -> None:
    transport = httpx.ASGITransport(app=create_app(), root_path=prefix)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for page in ("/docs", "/redoc"):
            response = await client.get(prefix + page)
            assert response.status_code == 200
            assert response.headers.get("cache-control") == "no-store"
            assert f"{prefix}/openapi.json" in response.text
            assets = re.findall(r'<(?:link|script)\b[^>]+(?:src|href)="([^"]+)"', response.text)
            assert any(url.endswith(".js") for url in assets)
            for url in assets:
                assert url.startswith(prefix + "/") and not url.startswith("//")
                asset = await client.get(url)
                assert asset.status_code == 200
                assert asset.headers.get("cache-control") == "private, no-cache"
                assert "text/html" not in asset.headers["content-type"]
            if page == "/docs":
                assert f'href="{prefix}/docs/offline"' in response.text
                assert '"validatorUrl": null' in response.text
                redirect_url = f"{prefix}/docs/oauth2-redirect"
                assert redirect_url in response.text
                assert (await client.get(redirect_url)).status_code == 200
            else:
                logo = await client.get(prefix + "/redoc/logo-mini.svg")
                assert logo.headers["content-type"] == "image/svg+xml"

        schema_response = await client.get(prefix + "/openapi.json")
        assert schema_response.headers.get("cache-control") == "no-store"
        schema = schema_response.json()
        assert "/health/live" in schema["paths"]
        assert "/docs" not in schema["paths"]
        guide = await client.get(prefix + "/docs/guide")
        assert guide.status_code == 200
        assert "content-disposition" not in guide.headers
        assert _embedded_schema(guide.text) == schema
        for target in ("/docs", "/redoc", "/openapi.json", "/docs/offline"):
            assert f'href="{prefix}{target}"' in guide.text
        download = await client.get(prefix + "/docs/offline")
        assert _embedded_schema(download.text) == schema


async def test_portable_docs_match_the_started_api(
    unauthenticated_memory_client: httpx.AsyncClient, tmp_path: Path
) -> None:
    client = unauthenticated_memory_client
    live = (await client.get("/openapi.json")).json()
    assert "/api/v1/auth/me" in live["paths"]
    assert "/api/v1/ws/{workspace_id}/results/{result_id}" in live["paths"]
    task = "/api/v1/ws/{workspace_id}/tasks/{task_id}"
    for suffix, method in (("/messages", "get"), ("/subscribe", "post")):
        operation = live["paths"][task + suffix][method]
        assert "after" in operation.get("description", "")
        assert "message_id" in operation["description"]
    operations = [op["operationId"] for path in live["paths"].values() for op in path.values()]
    assert len(set(operations)) == len(operations), "Generated clients need unique operation IDs"
    panel = live["paths"]["/sandbox-panel/{token}/{full_path}"]
    assert set(panel) == {"get", "post", "put", "patch", "delete", "head", "options"}

    directory = tmp_path / "exports"
    result = CliRunner().invoke(main, ["export-api-docs", "--output-dir", str(directory)])
    assert result.exit_code == 0, result.output
    assert json.loads((directory / "openapi.json").read_text(encoding="utf-8")) == live
    html = (directory / "cubeplex-api.html").read_text(encoding="utf-8")
    assert _embedded_schema(html) == live
    assert not re.search(r'<(?:script|link|img)\b[^>]+(?:src|href)="(?!data:)', html)
    for method, path in re.findall(r'href="#api/([A-Z]+)(/[^"]+)"', html):
        assert method.lower() in live["paths"][path], f"Broken guide entry for {method} {path}"

    download = await client.get("/docs/offline")
    assert download.status_code == 200
    assert 'attachment; filename="cubeplex-api.html"' == download.headers["content-disposition"]
    assert download.text == html
    assert not any(value in html for value in client.cookies.values())
