"""Exercise deployment CA trust over real TLS sockets, entirely on loopback."""

import asyncio
import json
import ssl
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cubeloop.providers.base import TextContent, UserMessage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cubeplex.config import config
from cubeplex.llm.builder import build_chain_model
from cubeplex.llm.config import ModelConfig, ProviderConfig
from cubeplex.llm.snapshot import LLMSnapshot, ModelPreset
from cubeplex.workers.model import build_worker_model
from cubeplex.workers.step import execute_step
from tests.e2e.external_fixtures import (
    Clients,
    claim_external,
    connected_worker,
)
from tests.fixtures.responses import response_events


def issue_certificate(directory: Path) -> tuple[ssl.SSLContext, Path]:
    ca = ec.generate_private_key(ec.SECP256R1())
    leaf = ec.generate_private_key(ec.SECP256R1())
    issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Temporary CA")])
    now = datetime.now(UTC)
    key_id = x509.SubjectKeyIdentifier.from_public_key(ca.public_key())
    builder = (
        x509.CertificateBuilder()
        .issuer_name(issuer)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
    )
    root = (
        builder.subject_name(issuer)
        .public_key(ca.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(key_id, critical=False)
        .sign(ca, hashes.SHA256())
    )
    cert = (
        builder.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")]))
        .public_key(leaf.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(key_id), critical=False
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False
        )
        .sign(ca, hashes.SHA256())
    )
    bundle = directory / "ca.pem"
    bundle.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    server = directory / "server.pem"
    server.write_bytes(
        leaf.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(server)
    return tls, bundle


@dataclass
class Endpoint:
    url: str
    ca: Path
    paths: list[str]


@pytest.fixture
async def endpoint(tmp_path: Path) -> AsyncIterator[Endpoint]:
    paths: list[str] = []
    session: str = ""

    async def handle(req: web.Request) -> web.Response:
        nonlocal session
        paths.append(req.path)
        assert req.headers.get("Authorization") == "Bearer synthetic"
        if req.path.startswith("/redirect/"):
            raise web.HTTPTemporaryRedirect("/v1/chat/completions")
        if req.path == "/v1/info":
            return web.json_response({"mode": "advanced-chat"})
        if req.path == "/v1/parameters":
            return web.json_response({"user_input_form": []})
        if req.path == "/v1/chat-messages":
            assert (await req.json())["query"] == "test"
            return web.Response(
                content_type="text/event-stream",
                text='data: {"event":"message","answer":"ok"}\n\n'
                'data: {"event":"message_end","conversation_id":"local"}\n\n',
            )
        if req.path == "/v1/capabilities":
            return web.json_response(
                {
                    "auth": {"type": "bearer", "required": True},
                    "features": {"run_submission": True, "run_status": True},
                    "endpoints": {
                        "runs": {"method": "POST", "path": "/v1/runs"},
                        "run_status": {"method": "GET", "path": "/v1/runs/{run_id}"},
                    },
                }
            )
        if req.path == "/v1/runs":
            session = (await req.json())["session_id"]
            return web.json_response({"run_id": "local"})
        if req.path == "/v1/runs/local":
            return web.json_response(
                {"run_id": "local", "session_id": session, "status": "completed", "output": "ok"}
            )
        if req.path == "/v1/.well-known/agent-card.json":
            return web.json_response(
                {
                    "supportedInterfaces": [
                        {
                            "protocolBinding": "HTTP+JSON",
                            "protocolVersion": "1.0",
                            "url": str(req.url.origin()) + "/v1",
                        }
                    ]
                }
            )
        if req.path == "/v1/message:send":
            return web.json_response({"message": {"role": "ROLE_AGENT", "parts": [{"text": "ok"}]}})
        if req.path == "/v1/responses":
            events = response_events(
                {
                    "id": "msg",
                    "role": "assistant",
                    "type": "message",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                }
            )
            return web.Response(
                content_type="text/event-stream",
                text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
            )
        assert req.path == "/v1/chat/completions"
        chunk = {
            "id": "one",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "chat",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        }
        return web.Response(
            content_type="text/event-stream",
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    tls, bundle = issue_certificate(tmp_path)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server(ssl=tls)
    try:
        yield Endpoint(str(server.make_url("/v1")), bundle, paths)
    finally:
        await server.close()


def model_config(url: str, api: str = "openai-completions") -> tuple[LLMSnapshot, ModelPreset]:
    preset = ModelPreset("private", "intranet/chat", (), "custom", True)
    provider = ProviderConfig(
        base_url=url,
        api_key="synthetic",
        api=api,
        models=[ModelConfig(id="chat", name="chat", context_window=8192, max_tokens=2048)],
    )
    return LLMSnapshot({"intranet": provider}, (preset,), {}), preset


@pytest.mark.parametrize(
    ("api", "path"),
    [("openai-completions", "/v1/chat/completions"), ("openai-responses", "/v1/responses")],
)
async def test_allowlisted_model_trusts_private_ca_without_a_proxy(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, api: str, path: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [endpoint.url])
    monkeypatch.setitem(config.multi_agent, "ca_file", str(endpoint.ca))
    async with AsyncExitStack() as stack:
        model = build_worker_model(*model_config(endpoint.url, api), stack=stack)
        answer = await model.generate(messages=[UserMessage(content=[TextContent(text="ask")])])
        assert endpoint.paths == [path]
        assert answer.content[0].text == "ok"


@pytest.mark.parametrize("case", ["untrusted", "wrong-host", "redirect", "single"])
async def test_private_ca_cannot_bypass_verification_or_change_single_agent_trust(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    url = endpoint.url
    if case == "wrong-host":
        url = url.replace("127.0.0.1", "localhost")
    if case == "redirect":
        url = url.replace("/v1", "/redirect")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    if case == "untrusted":
        # Explicitly test that ambient CA settings do not enable trust for the worker.
        monkeypatch.setenv("SSL_CERT_FILE", str(endpoint.ca))
    monkeypatch.setitem(config.multi_agent, "allowed_model_base_urls", [url])
    monkeypatch.setitem(
        config.multi_agent, "ca_file", None if case == "untrusted" else str(endpoint.ca)
    )
    async with AsyncExitStack() as stack:
        if case == "single":
            model = build_chain_model(*model_config(url))
            stack.push_async_callback(model.provider._client.close)
        else:
            model = build_worker_model(*model_config(url), stack=stack)
        answer = await model.generate(messages=[UserMessage(content=[TextContent(text="ask")])])
        assert answer.stop_reason == "error"
        assert endpoint.paths == (["/redirect/chat/completions"] if case == "redirect" else [])


async def test_external_worker_uses_vault_and_private_ca_for_probe_and_submission(
    endpoint: Endpoint,
    monkeypatch: pytest.MonkeyPatch,
    four_layer_admin_and_member: Clients,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, (member, ws, uid) = four_layer_admin_and_member
    from ipaddress import ip_network

    from cubeplex.services.agent_adapters import network

    monkeypatch.setattr(network, "_NETWORKS", (ip_network("127.0.0.1/32"),))
    admin = four_layer_admin_and_member[0][0]
    tasks = f"/api/v1/ws/{ws}/tasks"
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    expected = {
        "chatflow": ["/v1/info", "/v1/parameters", "/v1/chat-messages"],
        "a2a": ["/v1/.well-known/agent-card.json", "/v1/message:send"],
        "hermes": ["/v1/capabilities", "/v1/runs", "/v1/runs/local"],
    }
    for case in [*expected, "wrong-host", "untrusted", "missing", "redirect"]:
        url = endpoint.url
        ca: str | None = str(endpoint.ca)
        if case == "hermes":
            url = url.removesuffix("/v1")
        elif case == "wrong-host":
            url = url.replace("127.0.0.1", "localhost")
        elif case == "untrusted":
            ca = None
            monkeypatch.setenv("SSL_CERT_FILE", str(endpoint.ca))
        elif case == "missing":
            ca = str(endpoint.ca.with_name("missing.pem"))
        elif case == "redirect":
            url = url.replace("/v1", "/redirect")
        if case not in expected:
            invalid = await admin.post(
                f"/api/v1/ws/{ws}/external-workers",
                json={
                    "name": case,
                    "protocol": "chatflow",
                    "endpoint": url,
                    "api_key": "synthetic",
                    "ca_pem": Path(ca).read_text() if ca and case != "missing" else ca,
                },
            )
            if case == "missing":
                assert invalid.status_code == 422
                continue
            assert invalid.is_success, invalid.text
            path = f"/api/v1/ws/{ws}/external-workers/{invalid.json()['id']}"
            endpoint.paths.clear()
            check = await admin.post(path + "/check")
            assert check.json()["last_check"]["error"]
            assert (await admin.post(path + "/publish")).status_code == 422
            assert endpoint.paths == (["/redirect/info"] if case == "redirect" else [])
            continue
        role, _, parent, _ = await connected_worker(
            four_layer_admin_and_member,
            monkeypatch,
            case,
            url,
            api_key="synthetic",
            ca_pem=endpoint.ca.read_text(),
            live=True,
            name=case,
        )
        await claim_external(session_factory, parent, root=True)
        endpoint.paths.clear()
        sent = await member.post(
            f"{tasks}/{parent['task_id']}/external",
            json={
                "agent_id": role,
                "client_message_id": case,
                "content": "test",
            },
        )
        assert sent.is_success, sent.text
        child = sent.json()
        await execute_step(await claim_external(session_factory, child))
        path = f"{tasks}/{child['task_id']}"
        state = (await member.get(path + "/external")).json()["state"]
        assert state == "success", (case, endpoint.paths)
        assert endpoint.paths == expected[case]
        assert (await member.get(path)).json()["result"] == "ok"


async def test_connection_checks(endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    from ipaddress import ip_network

    from cubeplex.services.agent_adapters import network
    from cubeplex.services.agent_adapters.checks import check_connection

    # Permit the test socket only, with a CA trusted by one connection.
    monkeypatch.setattr(network, "_NETWORKS", (ip_network("127.0.0.1/32"),))
    settings = {"endpoint": endpoint.url, "kind": "chatflow", "timeout_seconds": 3, "ca_pem": None}
    assert (await check_connection(settings, "synthetic", 1, 1))["error"] == "connection_failed"
    trusted = {**settings, "ca_pem": endpoint.ca.read_text()}
    for kind, base in (
        ("chatflow", endpoint.url),
        ("a2a", endpoint.url),
        ("hermes", endpoint.url.removesuffix("/v1")),
    ):
        result = await check_connection(
            {**trusted, "kind": kind, "endpoint": base}, "synthetic", 2, 1
        )
        assert result["error"] is None and result["capabilities"]
    redirect = {**trusted, "endpoint": endpoint.url.replace("/v1", "/redirect")}
    assert (await check_connection(redirect, "synthetic", 3, 1))["error"] == "redirect_refused"
    assert (await check_connection(settings, "synthetic", 4, 1))["error"] == "connection_failed"
    assert endpoint.paths == [
        "/v1/info",
        "/v1/parameters",
        "/v1/.well-known/agent-card.json",
        "/v1/capabilities",
        "/redirect/info",
    ]


async def test_forbidden_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from cubeplex.services.agent_adapters.checks import check_connection
    from cubeplex.services.agent_adapters.network import checked_url

    for host in ("127.0.0.1", "169.254.169.254", "[::1]", "8.8.8.8", "user:pass@10.1.1.1"):
        with pytest.raises(ValueError):
            checked_url("https://" + host)
    records = [(2, 1, 6, "", (host, 443)) for host in ("10.1.1.1", "127.0.0.1")]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=records))
    settings = {
        "endpoint": "https://example.invalid",
        "kind": "agent",
        "timeout_seconds": 3,
        "ca_pem": None,
    }
    assert (await check_connection(settings, "synthetic", 1, 1))["error"] == "forbidden_address"
