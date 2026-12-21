"""Pydantic response schemas for conversation endpoints.

These are documentation of the frontend contract; the FastAPI route handlers
currently return ``dict[str, object]`` for back-compat with existing
fields. The serializer in :mod:`cubeplex.streams.hitl_resume` produces a
dict that conforms to :data:`PendingHitl`.
"""

from typing import Any, Literal

from cubeloop.providers.base import ReasoningControl
from pydantic import BaseModel, ConfigDict, Field

from cubeplex.api.schemas.background_tasks import (
    BackgroundTaskEventPageResponse,
    BackgroundTaskSummaryOut,
)
from cubeplex.llm.direct import DirectModel
from cubeplex.services.usage import UsageSummary


class ConversationOut(BaseModel):
    id: str
    title: str
    superagent_id: str | None = None
    agent_form: dict[str, Any] | None = None
    direct_agent_id: str | None = None
    single_run: dict[str, Any] | None = None
    member_model: DirectModel | None = None
    multi_agent: bool
    topic_id: str | None
    is_pinned: bool
    is_group_chat: bool
    created_at: str
    updated_at: str
    model_key: str | None
    reasoning: ReasoningControl


class ConversationPage(BaseModel):
    conversations: list[ConversationOut]
    total: int
    limit: int
    offset: int


class StopRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")


class StopAllRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_generation: int = Field(strict=True, ge=0)


class ExecutionGenerationResponse(BaseModel):
    execution_generation: int


class AdmittedRunResponse(BaseModel):
    run_id: str | None


class StopRunResponse(BaseModel):
    run_id: str
    accepted: bool
    cleanup_pending: bool


class StopAllResponse(BaseModel):
    execution_generation: int
    accepted: bool
    cleanup_pending: bool


class DeleteConversationResponse(BaseModel):
    deleted: bool
    cleanup_pending: bool


class InviteToGroupRequest(BaseModel):
    """Request body for inviting workspace members into a conversation."""

    user_ids: list[str] = Field(min_length=1, max_length=20)


class ConversationParticipantOut(BaseModel):
    """Hydrated conversation participant row."""

    id: str
    conversation_id: str
    user_id: str
    joined_at: str
    display_name: str | None = None
    email: str | None = None
    avatar_url: str | None = None
    avatar_seed: str | None = None
    avatar_style: str | None = None


class ListConversationParticipantsResponse(BaseModel):
    items: list[ConversationParticipantOut]


class AskUserOption(BaseModel):
    label: str
    value: str
    description: str | None = None
    allow_input: bool = False


class AskUserQuestion(BaseModel):
    key: str
    prompt: str
    options: list[AskUserOption] | None = None
    multi_select: bool
    required: bool


class PendingHitlAskUser(BaseModel):
    run_id: str
    question_id: str
    kind: Literal["ask_user"]
    requested_at: str  # ISO 8601 UTC, e.g. "2026-06-02T12:34:56+00:00"
    questions: list[AskUserQuestion]
    actor_user_id: str | None = None
    actor_display_name: str | None = None


class PendingHitlSandboxConfirm(BaseModel):
    run_id: str
    question_id: str
    kind: Literal["sandbox_confirm"]
    requested_at: str
    tool_call_id: str
    command: str
    matched_pattern: str
    actor_user_id: str | None = None
    actor_display_name: str | None = None


PendingHitl = PendingHitlAskUser | PendingHitlSandboxConfirm


class HistoryBlock(BaseModel):
    """Content block. Only text blocks have a text field. Preserve provider extensions."""

    model_config = ConfigDict(extra="allow")
    type: str
    text: str | None = None


class HistoryMessage(BaseModel):
    """Pending turns may lack a checkpoint sequence. Associate replies using run_id."""

    model_config = ConfigDict(extra="allow")
    id: str | None = None
    seq: int | None = None
    role: str
    run_id: str | None = None
    timestamp: int | float | None = None
    content: list[HistoryBlock] | str
    metadata: dict[str, Any] | None = None


class HistoryPage(BaseModel):
    messages: list[HistoryMessage]
    oldest_seq: int | None = Field(description="Exclusive before_seq for the preceding page.")
    has_more: bool


class ConversationBootstrap(HistoryPage):
    execution_generation: int
    background_summary: BackgroundTaskSummaryOut
    background_events: BackgroundTaskEventPageResponse


class RunError(BaseModel):
    run_id: str | None
    error_code: str | None
    error_params: dict[str, Any] | None
    error_message: str | None


class ActiveRun(RunError):
    status: str
    user_message: str | None
    started_at: str
    last_event_id: str | None


class SingleAgentBootstrap(ConversationBootstrap):
    """Original single-run view. Resume the run stream with its Redis ID."""

    todos: list[dict[str, Any]] | None
    active_run: ActiveRun | None
    last_run_status: str | None
    last_run_error: RunError | None
    usage_summary: UsageSummary
    pending_hitl: PendingHitl | None
    stop_all: dict[str, Any] | None
    run_control: dict[str, Any] | None
    pending_steers: list[dict[str, str]]
