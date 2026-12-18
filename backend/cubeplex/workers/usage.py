"""Meter the provider legs of worker turns, including compaction and fallback."""

from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from cubeloop.providers.base import BaseProvider, Model

from cubeplex.db.engine import async_session_maker
from cubeplex.llm.snapshot import LLMSnapshot
from cubeplex.models.billing import BillingEvent, LlmBillingEvent
from cubeplex.models.execution_attempt import ExecutionAttempt
from cubeplex.models.public_id import generate_public_id
from cubeplex.repositories.billing import BillingRepository


def tokens(body: dict[str, Any] | None, *, anthropic: bool) -> dict[str, int]:
    usage = (body or {}).get("usage") or {}
    if not isinstance(usage, dict):
        return {}
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = (
        usage.get("cache_read_input_tokens")
        if anthropic
        else (details.get("cached_tokens") if isinstance(details, dict) else None)
    )
    values = {
        "input": usage.get("prompt_tokens", usage.get("input_tokens")),
        "output": usage.get("completion_tokens", usage.get("output_tokens")),
        "cache_read": cached,
        "cache_write": usage.get("cache_creation_input_tokens"),
    }
    counts = {k: v for k, v in values.items() if type(v) is int and v >= 0}
    # OpenAI includes cached tokens in prompt tokens. Anthropic reports disjoint buckets.
    if not anthropic and "input" in counts and "cache_read" in counts:
        counts["input"] -= counts["cache_read"]
        if counts["input"] < 0:
            return {}
    return counts


def observe(
    provider: BaseProvider, snap: LLMSnapshot, attempt: ExecutionAttempt, actor: str, kind: str
) -> None:
    # A new request, including a retry of identical content, gets its own billing PK.
    current: ContextVar[tuple[str, datetime] | None] = ContextVar("worker_call", default=None)

    def start(payload: dict[str, Any], model: Model) -> None:
        current.set((generate_public_id("bill"), datetime.now(UTC)))

    async def finish(
        body: dict[str, Any] | None, model: Model, error: BaseException | None
    ) -> None:
        call = current.get()
        if not call:
            return
        key, started = call
        ended = datetime.now(UTC)
        config = snap.providers[model.provider_id]
        price = next(m.cost for m in config.models if m.id == model.id)
        anthropic = config.api == "anthropic-messages"
        counts = tokens(body, anthropic=anthropic)
        # Provider configuration uses zero for missing rates. It cannot prove free usage.
        required = {"input", "output", "cache_read"}
        if anthropic:
            required.add("cache_write")
        priced = required.issubset(counts) and all(
            not count or getattr(price, name) > 0 for name, count in counts.items()
        )
        amount = round(sum(count * getattr(price, name) for name, count in counts.items()))
        trial = attempt.intent.get("trial_id")
        event = BillingEvent(
            id=key,
            org_id=attempt.org_id,
            workspace_id=attempt.workspace_id,
            conversation_id=attempt.conversation_id,
            user_id=actor,
            attempt_id=attempt.id,
            trial_id=trial,
            event_type=("trial_" if trial else "") + kind,
            started_at=started,
            ended_at=ended,
            duration_ms=max(0, round((ended - started).total_seconds() * 1000)),
            currency=price.currency,
            cost_amount_micro=amount if priced else 0,
            status="error" if error or not body else "success",
        )
        detail = LlmBillingEvent(
            billing_event_id=key,
            provider=model.provider_id,
            model_id=model.id,
            usage_fields=",".join(counts),
            price_known=priced,
            error_class=type(error).__name__ if error else None,
            **{name + "_tokens": value for name, value in counts.items()},
        )
        async with async_session_maker() as session:
            await BillingRepository(session, org_id=attempt.org_id).insert_llm_event(event, detail)

    provider.subscribe_request(start)
    provider.subscribe_response(finish)
