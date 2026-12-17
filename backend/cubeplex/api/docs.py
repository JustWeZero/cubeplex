"""Serve the API reference without CDN, font or validation requests."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_oauth2_redirect_html
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cubeplex.config import config

_templates = Environment(loader=PackageLoader("cubeplex.api"), autoescape=True)
OFFLINE_FILENAME = "cubeplex-api.html"


def render_api_docs(schema: dict[str, Any]) -> str:
    return _templates.get_template("api-reference.html").render(schema=schema)


def _docs_cache(app: ASGIApp, schema: str) -> ASGIApp:
    # These URLs are stable across upgrades. Revalidate local assets using their ETags.
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").removeprefix(scope.get("root_path", "").rstrip("/"))
        if path not in (schema, "/docs", "/redoc") and not path.startswith(("/docs/", "/redoc/")):
            await app(scope, receive, send)
            return

        async def send_with_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                assets = path.startswith("/docs/assets/") or path == "/redoc/logo-mini.svg"
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-cache" if assets else "no-store"
            await send(message)

        await app(scope, receive, send_with_policy)

    return serve


def mount_api_docs(app: FastAPI) -> None:
    schema = app.openapi_url
    redirect = app.swagger_ui_oauth2_redirect_url
    if not schema or not redirect:
        return

    app.add_middleware(_docs_cache, schema=schema)

    # Only use the packaged files. The package's installer patches FastAPI process-wide.
    assets = StaticFiles(packages=[("fastapi_standalone_docs", "static")])
    app.mount("/docs/assets", assets, name="api-docs-assets")

    async def swagger_ui_html(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path", "").rstrip("/")
        return HTMLResponse(
            _templates.get_template("swagger.html").render(
                title=app.title,
                root=root,
                schema=root + schema,
                redirect=root + redirect,
                csrf_cookie=config.get("auth.csrf_cookie_name", "cubeplex_csrf"),
            )
        )

    async def swagger_ui_redirect(request: Request) -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    async def redoc_html(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path", "").rstrip("/")
        return get_redoc_html(
            openapi_url=root + schema,
            title=f"{app.title} - ReDoc",
            redoc_js_url=f"{root}/docs/assets/redoc/redoc.standalone.js",
            redoc_favicon_url=f"{root}/docs/assets/fastapi/favicon.png",
            with_google_fonts=False,
        )

    async def redoc_logo(request: Request) -> Response:
        # This build of ReDoc looks for the logo relative to the page URL.
        return await assets.get_response("redoc/logo-mini.svg", request.scope)

    def guide_schema(request: Request) -> dict[str, Any]:
        # Match FastAPI's per-request /openapi.json without mutating its cached schema.
        spec = app.openapi()
        root = request.scope.get("root_path", "").rstrip("/")
        servers = spec.get("servers", [])
        if root and app.root_path_in_servers and not any(s.get("url") == root for s in servers):
            spec = {**spec, "servers": [{"url": root}, *servers]}
        return spec

    def api_guide(request: Request) -> HTMLResponse:
        root = request.scope.get("root_path", "").rstrip("/")
        return HTMLResponse(
            _templates.get_template("api-reference.html").render(
                schema=guide_schema(request), root=root
            ),
        )

    def download_api_docs(request: Request) -> HTMLResponse:
        return HTMLResponse(
            render_api_docs(guide_schema(request)),
            headers={"Content-Disposition": f'attachment; filename="{OFFLINE_FILENAME}"'},
        )

    app.add_route("/docs", swagger_ui_html, include_in_schema=False)
    app.add_route("/docs/guide", api_guide, name="api-guide", include_in_schema=False)
    app.add_route("/docs/offline", download_api_docs, include_in_schema=False)
    app.add_route(redirect, swagger_ui_redirect, include_in_schema=False)
    app.add_route("/redoc", redoc_html, include_in_schema=False)
    app.add_route("/redoc/logo-mini.svg", redoc_logo, include_in_schema=False)
