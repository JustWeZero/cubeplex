"""Producer-bound task results and authorized file operations."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class ResultProducer(BaseModel):
    instance_id: str
    attempt_id: str


class ResultValidation(BaseModel):
    """unknown means that no verified business validation evidence is available."""

    source: str
    status: str


class FileReference(BaseModel):
    file_id: str
    version: int = Field(
        ge=1, description="Immutable file revision, independent of schema_version."
    )


class ResultEnvelope(BaseModel):
    """Shared by GET /results/{result_id} and small task_updated.data.result payloads."""

    result_id: str
    schema_version: str
    producer: ResultProducer
    validation: ResultValidation
    artifacts: list[FileReference]
    sources: list[str] = Field(default_factory=list)
    original: str | None = None
    unmet_requirements: list[str] = Field(default_factory=list)


class TextResult(ResultEnvelope):
    type: Literal["text"]
    data: str


class JsonResult(ResultEnvelope):
    type: Literal["json"]
    data: dict[str, Any] | list[Any]


AgentResultOut = Annotated[JsonResult | TextResult, Field(discriminator="type")]


class FileOperationOut(BaseModel):
    operation_id: str
    actor_user_id: str
    task_id: str
    instance_id: str
    attempt_id: str
    operation: Literal["create", "modify", "delete", "transfer"]
    recipient_id: str | None
    file_id: str
    name: str
    expected_version: int
    previous_version: int
    version: int | None
    outcome: str
    created_at: str = Field(json_schema_extra={"format": "date-time"})


RESULT_EXAMPLE = {
    "result_id": "ares-00000000000002",
    "type": "json",
    "schema_version": "1",
    "producer": {
        "instance_id": "ains-00000000000002",
        "attempt_id": "eat-00000000000002",
    },
    "data": [{"label": "Reviewed", "value": 18}, {"label": "Pending", "value": 3}],
    "validation": {"source": "unknown", "status": "unknown"},
    "artifacts": [{"file_id": "mfile-00000000000001", "version": 2}],
}
