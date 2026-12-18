"""Model settings shared by native worker turns, summaries and draft previews."""

from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

import httpx
from cubeloop.errors import ContextLengthExceeded, ModelNotFound, RateLimited
from cubeloop.providers.anthropic import AnthropicProvider, CacheMarkerPolicy
from cubeloop.providers.base import ReasoningControl, chain_providers
from cubeloop.providers.fallback import FallbackBoundModel
from cubeloop.providers.openai import OpenAIProvider
from cubeloop.providers.openai_responses import OpenAIResponsesProvider
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.config import config, worker_timeout_seconds
from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.llm.builder import build_chain_model
from cubeplex.llm.resolver import parse_model_ref
from cubeplex.llm.snapshot import LLMSnapshot, ModelPreset, load_llm_snapshot
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.services.orchestration.tls import multi_agent_ssl_context
from cubeplex.workers.chat_stream import LocalChatClient
from cubeplex.workers.responses_stream import LocalResponsesClient


class WorkerModelError(ValueError):
    """The selected model is outside the deployment's approved endpoints."""


async def load_snapshot_and_release(
    session: AsyncSession,
    org_id: str,
    backend: EncryptionBackend,
    *,
    selected: dict[str, Any] | None = None,
) -> LLMSnapshot:
    """Previews and background summaries only need the DB until inference starts."""
    from cubeplex.llm.direct import DirectModel, direct_snapshot

    snapshot = (
        await direct_snapshot(session, org_id, backend, DirectModel.model_validate(selected))
        if selected
        else await load_llm_snapshot(session, org_id, backend)
    )
    await session.close()
    return snapshot


def _endpoint(value: object) -> httpx.URL:
    if isinstance(value, str):
        try:
            url = httpx.URL(value.rstrip("/"))
        except httpx.InvalidURL:
            pass
        else:
            if (
                url.scheme in ("http", "https")
                and url.host
                and not (url.userinfo or url.query or url.fragment)
            ):
                return url
    raise WorkerModelError("An explicit HTTP(S) model base URL is required")


def build_worker_model(
    snap: LLMSnapshot,
    preset: ModelPreset,
    *,
    stack: AsyncExitStack,
    meter: tuple[ExecutionAttempt, str, str] | None = None,
    reasoning: ReasoningControl | None = None,
    selected: dict[str, Any] | None = None,
    cache_policy_factory: Callable[[str], CacheMarkerPolicy | None] | None = None,
) -> Any:
    allowed = config.get("multi_agent.allowed_model_base_urls")
    if allowed is not None:
        if not isinstance(allowed, list):
            raise WorkerModelError("multi_agent.allowed_model_base_urls must be a list")
        endpoints = {_endpoint(url) for url in allowed}
        for ref in preset.chain:
            slug, _ = parse_model_ref(ref)
            cfg = snap.providers[slug]
            if (
                cfg.api not in ("openai-completions", "openai-responses")
                or _endpoint(cfg.base_url) not in endpoints
            ):
                raise WorkerModelError("Model endpoint outside multi_agent.allowed_model_base_urls")
        try:
            verify = multi_agent_ssl_context()
        except (OSError, ValueError):
            raise WorkerModelError("Cannot load multi_agent.ca_file as a PEM CA bundle") from None

    read_timeout = worker_timeout_seconds("model_read")
    model = build_chain_model(
        snap, preset, reasoning=reasoning, cache_policy_factory=cache_policy_factory
    )
    if selected:
        params = {k: selected[k] for k in ("temperature", "max_tokens") if k in selected}
        model = replace(model, spec=model.spec.model_copy(update=params))
    for provider in chain_providers(model):
        if meter:
            from cubeplex.workers.usage import observe

            observe(provider, snap, *meter)
            # Keep retries visible to the bound model and its provider listeners.
            if isinstance(provider, AnthropicProvider):
                stack.push_async_callback(provider._client.close)
                provider._client = provider._client.with_options(max_retries=0)
        if not isinstance(provider, OpenAIProvider | OpenAIResponsesProvider):
            continue
        # The pinned CubeLoop provider has no transport arguments on its constructor.
        client = provider._client
        stack.push_async_callback(client.close)
        timeout = httpx.Timeout(client.timeout)
        timeout.read = read_timeout
        if allowed is None:
            provider._client = client.with_options(
                timeout=timeout, max_retries=0 if meter else client.max_retries
            )
        else:
            sdk = LocalChatClient if isinstance(provider, OpenAIProvider) else LocalResponsesClient
            provider._client = sdk(
                api_key=client.api_key,
                base_url=client.base_url,
                default_headers={
                    key: value
                    for key, value in client.default_headers.items()
                    if isinstance(value, str)
                },
                timeout=timeout,
                max_retries=0,
                http_client=httpx.AsyncClient(
                    auth=client._client.auth,
                    verify=verify,
                    trust_env=False,
                    follow_redirects=False,
                ),
            )
            stack.push_async_callback(provider._client.close)
    if allowed is not None and isinstance(model, FallbackBoundModel):
        # A disconnect can leave the previous request running. Only switch on rejection.
        model = replace(
            model,
            trigger_errors=frozenset({ContextLengthExceeded, ModelNotFound, RateLimited}),
            max_retries_per_model=0,
        )
    return model
