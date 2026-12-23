"""Workspace API projections shared by conversation, task and result routes."""

import json
from typing import Annotated, Any, Literal

from cubeloop.hitl.types import HitlPayload
from pydantic import BaseModel, ConfigDict, Field

from cubeplex.api.schemas.conversations import ConversationBootstrap


class ErrorDetail(BaseModel):
    detail: str


class ErrorMessage(BaseModel):
    error_code: str
    message: str
    status: Literal["error"] | None = None
    details: str | None = None


class FieldIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str
    input: Any = None
    ctx: dict[str, Any] | None = None


class InputError(BaseModel):
    """A domain rejection has a string detail. Invalid fields produce a list of issues."""

    detail: str | list[FieldIssue]


class DrainNotice(BaseModel):
    code: Literal["draining"]
    message: str


class DrainResponse(BaseModel):
    error: DrainNotice


READ_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorDetail, "description": "Sign in or refresh authentication."},
    403: {
        "description": "Workspace access, policy or CSRF check failed.",
        "model": ErrorDetail | ErrorMessage,
    },
    404: {
        "description": "Resource unavailable to this user in the current workspace.",
        "model": ErrorDetail,
    },
}
WRITE_ERRORS = {
    **READ_ERRORS,
    409: {
        "description": "State, revision or idempotency conflict. Reload before retrying.",
        "model": ErrorDetail,
    },
}
QUEUE_ERRORS = {
    **WRITE_ERRORS,
    429: {
        "description": "Worker queue full. Back off before retrying the same request.",
        "model": ErrorDetail,
    },
}

AttemptStatus = Literal[
    "queued",
    "running",
    "blocked",
    "preparing",
    "waiting",
    "reconciling",
    "completed",
    "failed",
    "cancelled",
]


class SendMessageResponse(BaseModel):
    """Single-agent run receipt when the client requests JSON."""

    model_config = ConfigDict(extra="forbid")
    run_id: str


class WorkerMessageResponse(SendMessageResponse):
    """Multi-agent admission. Follow task_id and attempt_id for progress and results."""

    conversation_id: str
    task_id: str | None
    status: AttemptStatus
    instance_id: str
    session_id: str
    attempt_id: str
    agent_id: str


class AgentInstanceOut(BaseModel):
    """Use id as recipient_instance_id only when reusable is true."""

    id: str
    agent_id: str
    revision_id: str | None
    reusable: bool


CURSOR_PATTERN = r"^(0|[1-9][0-9]{0,18})$"
Cursor = Annotated[str, Field(pattern=CURSOR_PATTERN, examples=["100"])]


class AttemptOut(WorkerMessageResponse):
    """One attempt, including superseded attempts. Use tasks for the current outcome."""

    created_at: str = Field(json_schema_extra={"format": "date-time"})


class ToolActivityOut(BaseModel):
    position: int
    name: str | None
    status: Literal[
        "started", "running", "succeeded", "failed", "cancelled", "not_executed", "unknown"
    ]
    reason: Literal["failed", "no_result"] | None = None


class ToolJobOut(BaseModel):
    job_id: str
    revision: int
    state: str
    accepted_at: str | None
    remote_cancel: str | None


class TaskOut(BaseModel):
    """Current authorized attempt. Links to tasks outside the projection can be null."""

    task_id: str
    elapsed_ms: int | None = None
    usage: dict[str, Any] | None = None
    external: bool = False
    wait_kind: str | None = None
    active_job_count: int = 0
    ready_job_count: int = 0
    jobs: list[ToolJobOut] = Field(default_factory=list)
    tool_calls: list[ToolActivityOut] = Field(default_factory=list)
    protocol: str | None = None
    inbox_summary: bool = False
    autonomous: bool = False
    root_task_id: str | None = Field(description="Root of this delegation tree.")
    parent_task_id: str | None = Field(description="Task that delegated this child.")
    follows: str | None = Field(description="Earlier task continued by this follow-up.")
    goal_revision: int
    attempt_id: str
    run_id: str
    instance_id: str
    session_id: str
    agent_id: str = Field(description="supervisor or a published specialist ID.")
    status: AttemptStatus
    business_status: str | None = None
    step_id: str | None = None
    pending_actions: list[dict[str, str]] = Field(default_factory=list)
    final_result_ref: str | None = None
    unmet_requirements: list[str] = Field(default_factory=list)
    pause_reason: str | None = None
    timing: dict[str, int] | None = None
    queue_wait: Literal["dispatcher", "broker", "worker"] | None = None
    goal: str
    reason: str | None = None
    required: bool | None = None
    result_ref: str | None = Field(description="Use this ID with GET /results/{result_id}.")
    result: str | None = Field(description="Short output text only. Fetch result_ref for data.")
    start_after: list[str]
    submit_after: list[str]


class ExternalOperationOut(BaseModel):
    """Remote evidence is independent of the local task status."""

    operation_id: str
    target: str
    state: Literal[
        "pending",
        "unknown",
        "success",
        "cancelled",
        "denied",
        "rejected",
        "needs_input",
        "target_changed",
    ]
    target_revision: str | None = None
    changes: list[str] | None = None
    missing: dict[str, Any] | None = None
    files: list[dict[str, Any]] | None = None
    workflow_events: list[dict[str, Any]] | None = None
    input_sources: dict[str, Any] | None = None
    attachment_delivery: dict[str, Any] | None = None
    remote_id_received: bool
    verification: Literal["automatic", "manual", "verified"] | None = None
    state_version: int | None = None
    verify_until: str | None = None
    records: list[dict[str, Any]] | None = None
    reason: str | None = Field(default=None, description="When supplied, a local reason code.")


class SubscriptionReceipt(BaseModel):
    subscription_id: str


class MessageReceipt(BaseModel):
    message_id: str
    sequence: Cursor


class _InboxItem(MessageReceipt):
    model_config = ConfigDict(extra="forbid")
    source_task_id: str
    content: str
    request_id: str | None


class InboxMessage(_InboxItem):
    kind: Literal["publish", "request", "reply"]
    topic: str


class ResultNotice(_InboxItem):
    """Only a system notification has a top-level result_ref. A topic alone proves nothing."""

    kind: Literal["publish"]
    topic: Literal["result"]
    result_ref: str


class TaskLink(BaseModel):
    id: str
    source_task_id: str
    recipient_task_id: str
    topic: str
    created_at: str = Field(json_schema_extra={"format": "date-time"})


class SubscriptionLink(TaskLink):
    kind: Literal["subscribe"]


class DeliveryLink(TaskLink):
    sequence: Cursor
    result_attempt_id: str | None = None
    kind: Literal["publish", "request", "reply"]
    message_id: str


class GraphInstance(BaseModel):
    instance_id: str
    agent_id: str


class ExecutionView(BaseModel):
    cursor: Cursor = Field(description="Decimal conversation position for Last-Event-ID.")
    tasks: list[TaskOut]
    links: list[SubscriptionLink | DeliveryLink]


class ExecutionGraph(ExecutionView):
    attempts: list[AttemptOut]
    instances: list[GraphInstance]


class PendingApproval(BaseModel):
    conversation_id: str
    session_id: str
    run_id: str
    attempt_id: str
    task_id: str | None
    instance_id: str
    approval_id: str
    question_id: str
    version: int
    payload: HitlPayload


class ApprovalReceipt(BaseModel):
    status: Literal["queued"]
    run_id: str


class MultiAgentBootstrap(ConversationBootstrap, ExecutionView):
    """Apply this authorized snapshot before opening the conversation stream."""

    roots: list[AttemptOut] = Field(
        description="Visible attempts, including children. Group tasks by root_task_id."
    )
    active_runs: list[AttemptOut]
    pending_approvals: list[PendingApproval]
    todos: None
    active_run: None
    last_run_status: None
    pending_hitl: None
    stop_all: None
    run_control: None


RUN_STREAM = {
    "text/event-stream": {
        "schema": {"type": "string", "description": "SSE with Redis stream IDs."},
        "example": (
            'id: 0-2\ndata: {"event_id":"0-2","type":"done","timestamp":"2026-12-16T12:00:00Z",'
            '"agent_id":null,"agent_name":null,"data":{}}\n\n'
        ),
    }
}
MESSAGE_RESPONSES = {
    **QUEUE_ERRORS,
    400: {
        "model": ErrorDetail | ErrorMessage,
        "description": "Invalid content, attachment, model or execution target.",
    },
    503: {
        "model": DrainResponse,
        "description": "Server draining. Retry the same message after the indicated delay.",
        "headers": {"Retry-After": {"schema": {"type": "integer", "example": 5}}},
    },
    200: {
        "description": (
            "Multi-agent conversations always return a JSON receipt. Single-agent runs "
            "also support Accept: text/event-stream. Direct install results use SSE."
        ),
        "content": {
            **RUN_STREAM,
            "application/json": {
                "example": {
                    "run_id": "7508e03f-4920-4604-a1be-f131cc62a2a5",
                    "conversation_id": "conv-00000000000001",
                    "status": "queued",
                    "task_id": "tsk-00000000000001",
                    "agent_id": "supervisor",
                    "instance_id": "ains-00000000000001",
                    "session_id": "ains-00000000000001",
                    "attempt_id": "eat-00000000000001",
                }
            },
        },
    },
}

RUN_CURSOR = {
    "parameters": [
        {
            "in": "header",
            "name": "Last-Event-ID",
            "description": "Last applied Redis run stream ID. Never use a conversation cursor.",
            "schema": {"type": "string", "examples": ["1734364800000-1"]},
        }
    ]
}

ETAG = {"ETag": {"description": "Weak validator for this view.", "schema": {"type": "string"}}}
BOOTSTRAP_RESPONSES = {
    **READ_ERRORS,
    200: {"description": "Current conversation snapshot.", "headers": ETAG},
    304: {"description": "If-None-Match matched the current snapshot.", "headers": ETAG},
}

TASK_EVENT = {
    "conversation_id": "conv-00000000000001",
    "task_id": "tsk-00000000000002",
    "session_id": "ains-00000000000002",
    "instance_id": "ains-00000000000002",
    "attempt_id": "eat-00000000000002",
    "run_id": "c6f14128-5711-48fd-bbe1-eee4d42ae55b",
    "type": "task_updated",
    "event_id": "cevt-00000000000101",
    "sequence": "101",
    "data": {"status": "completed", "goal_revision": 1, "result_ref": "ares-00000000000002"},
}
STREAM_RESPONSES = {
    **READ_ERRORS,
    400: {"model": ErrorDetail, "description": "Invalid decimal Last-Event-ID."},
    409: {
        "model": ErrorDetail,
        "description": "snapshot_required. Reload bootstrap for this actor and filter.",
    },
    200: {
        "description": (
            "Resume strictly after Last-Event-ID. Apply durable frames in order, deduplicate "
            "by event_id and save sequence only after applying the update. Heartbeats and "
            "text_delta have no id. On snapshot_required or access_revoked discard stale data."
        ),
        "content": {
            "text/event-stream": {
                "schema": {"type": "string"},
                "example": f"id: 101\ndata: {json.dumps(TASK_EVENT)}\n\n",
            }
        },
    },
}
