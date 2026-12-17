"""Direct choices are stable database IDs, independent of preset routing."""

from dataclasses import dataclass
from typing import Literal

from cubeloop.providers.capability import CapabilityDescriptor
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from cubeplex.credentials.encryption import EncryptionBackend
from cubeplex.llm.config import ModelConfig, ProviderConfig
from cubeplex.llm.controls import chain_controls
from cubeplex.llm.snapshot import LLMSnapshot, ModelPreset, _load_providers


class DirectModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    provider_id: str = Field(min_length=1, max_length=20)
    model_id: str = Field(min_length=1, max_length=20)
    temperature: float | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    reasoning_mode: Literal["on", "off", "auto"] | None = None


class ModelChoice(BaseModel):
    provider_id: str
    model_id: str
    provider_name: str
    display_name: str
    max_tokens: int
    temperature_min: float | None
    temperature_max: float | None
    reasoning_modes: tuple[str, ...]
    input_modalities: tuple[str, ...]
    streaming: Literal[True] = True
    tools: Literal[True] = True

    def validate_selection(self, selected: DirectModel) -> None:
        if selected.max_tokens is not None and selected.max_tokens > self.max_tokens:
            raise ValueError("Output token limit exceeded")
        if selected.temperature is not None and (
            self.temperature_min is None
            or self.temperature_max is None
            or not self.temperature_min <= selected.temperature <= self.temperature_max
        ):
            raise ValueError("Temperature unavailable")
        if selected.reasoning_mode and selected.reasoning_mode not in self.reasoning_modes:
            raise ValueError("Reasoning mode unavailable")


@dataclass(frozen=True)
class ResolvedModel:
    choice: ModelChoice
    provider: ProviderConfig
    model: ModelConfig


async def direct_models(
    db: AsyncSession, org_id: str, backend: EncryptionBackend
) -> list[ResolvedModel]:
    providers = await _load_providers(db, org_id, backend, direct=True)
    snap = LLMSnapshot(providers, (), {})
    result = []
    for pid, provider in providers.items():
        for model in provider.models:
            if not model.model_db_id or not {"streaming", "tools"}.issubset(model.verified_steps):
                continue
            cap = CapabilityDescriptor.model_validate(
                provider.model_capability_overrides.get(model.id, provider.capability)
            )
            temp = cap.temperature
            editable = temp.mode == "free" and "temperature" in model.verified_steps
            # Only the in-memory adapter uses a chain reference. Persist the two IDs.
            preset = ModelPreset(model.model_db_id, f"{pid}/{model.id}", (), "custom", True)
            controls = chain_controls(snap, preset)
            choice = ModelChoice(
                provider_id=pid,
                model_id=model.model_db_id,
                provider_name=provider.display_name,
                display_name=model.name,
                max_tokens=min(model.max_tokens, model.context_window),
                temperature_min=temp.min if editable else None,
                temperature_max=temp.max if editable else None,
                reasoning_modes=controls.modes if "reasoning" in model.verified_steps else (),
                input_modalities=controls.input_modalities,
            )
            result.append(ResolvedModel(choice, provider, model))
    return result


async def resolve_direct_model(
    db: AsyncSession, org_id: str, backend: EncryptionBackend, selected: DirectModel
) -> ResolvedModel:
    for entry in await direct_models(db, org_id, backend):
        choice = entry.choice
        if (choice.provider_id, choice.model_id) == (selected.provider_id, selected.model_id):
            choice.validate_selection(selected)
            return entry
    raise ValueError("Model unavailable. Select another verified model.")


async def direct_snapshot(
    db: AsyncSession, org_id: str, backend: EncryptionBackend, selected: DirectModel
) -> LLMSnapshot:
    entry = await resolve_direct_model(db, org_id, backend, selected)
    preset = ModelPreset(
        selected.model_id, f"{selected.provider_id}/{entry.model.id}", (), "custom", True
    )
    return LLMSnapshot({selected.provider_id: entry.provider}, (preset,), {})
