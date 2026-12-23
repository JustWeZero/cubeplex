"""Strict v1 declarations and local JSON Pointer evaluation for external jobs."""

import json
import re
from typing import Annotated, Any, Literal, Self

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from referencing import Registry

Data = dict[str, Any]
Pointer = Annotated[str, Field(pattern=r"^/(?:[^~]|~[01])*$")]
State = str | int | bool


def pointer(data: Any, path: str) -> Any:
    for token in path[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(data, dict) and key in data:
            data = data[key]
        elif (
            isinstance(data, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(data)
        ):
            data = data[int(key)]
        else:
            raise ValueError("Missing response field")
    return data


def _literal(value: Any) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key.casefold() in {"script", "$ref", "expression", "eval", "javascript"}:
                raise ValueError("Scripts and expressions are forbidden")
            _literal(child)
    elif isinstance(value, list):
        for child in value:
            _literal(child)
    elif isinstance(value, str) and re.search(r"(?i)(?:[a-z][a-z0-9+.-]*:)?//|\$\{|\{\{", value):
        raise ValueError("URLs and templates are forbidden")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Operation(Strict):
    tool: str = Field(min_length=1, max_length=128)
    args: Data

    @field_validator("tool")
    @classmethod
    def external(cls, value: str) -> str:
        if value in {"start_tool_job", "read_tool_job", "cancel_tool_job", "yield_for_jobs"}:
            raise ValueError("Only external tools are allowed")
        return value


class Idempotency(Strict):
    argument: str = Field(min_length=1)
    lookup: str = Field(min_length=1)
    lookup_argument: str = Field(min_length=1)
    echo: Pointer


class Submit(Operation):
    remote_id: Pointer


class Observe(Operation):
    state: Pointer
    pending: list[State] = Field(min_length=1)
    success: list[State] = Field(min_length=1)
    failure: list[State] = Field(min_length=1)
    cancelled: list[State]

    @model_validator(mode="after")
    def disjoint(self) -> Self:
        values = self.pending + self.success + self.failure + self.cancelled
        if len({(type(v), v) for v in values}) != len(values):
            raise ValueError("State groups must be disjoint")
        return self


class InlineResult(Strict):
    source: Literal["observe"] = Field(alias="from")
    pointer: Pointer


class Reference(Strict):
    source: Literal["submit", "observe"] = Field(alias="from")
    pointer: Pointer


def _argument(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"literal"}:
            return value["literal"]
        if {"from", "pointer", "literal"} & value.keys():
            return Reference.model_validate(value)
    return value


def resolve_args(args: Data, submit: Data, observe: Data | None = None) -> Data:
    resolved = {}
    for name, raw in args.items():
        value = _argument(raw)
        if isinstance(value, Reference):
            value = pointer(submit if value.source == "submit" else observe, value.pointer)
        resolved[name] = value
    _literal(resolved)
    return resolved


class Receipt(Strict):
    receipt_id: str = Field(min_length=1, max_length=20)
    remote_id: Pointer


class JobFields(Strict):
    version: Literal[1]
    mode: Literal["submit", "attach"] = "submit"
    observe: Observe
    result: InlineResult | Operation
    cancel: Operation | None = None
    purpose: str = Field(default="", max_length=2048)

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Expected version 1")
        return value


class JobRequest(JobFields):
    submit: Submit | Receipt

    @model_validator(mode="after")
    def exclusive(self) -> Self:
        if (self.mode == "attach") != isinstance(self.submit, Receipt):
            raise ValueError("Attach requires only receipt_id and remote_id in submit")
        return self


class StartToolJob(JobFields):
    """Resolved descriptor. Attached submit fields only come from the original call."""

    submit: Submit

    def classify(self, data: Data) -> str:
        op = self.observe
        try:
            value = pointer(data, op.state)
            for group, state in (
                (op.pending, "tracking"),
                (op.success, "ready"),
                (op.failure, "failed"),
                (op.cancelled, "cancelled"),
            ):
                if any(type(v) is type(value) and v == value for v in group):
                    if state == "ready" and isinstance(self.result, InlineResult):
                        if pointer(data, self.result.pointer) is None:
                            return "needs_review"
                    return state
        except ValueError:
            pass
        return "needs_review"

    def operations(self) -> list[Operation]:
        ops: list[Operation] = [self.submit, self.observe]
        if isinstance(self.result, Operation):
            ops.append(self.result)
        if self.cancel:
            ops.append(self.cancel)
        return ops

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        for op in self.operations():
            _literal(op.args)
            if op is self.submit:
                continue
            bound = False
            for raw in op.args.values():
                ref = _argument(raw)
                if isinstance(ref, Reference):
                    if ref.source == "observe" and op is not self.result:
                        raise ValueError("Only result may reference observe")
                    bound |= ref.pointer == self.submit.remote_id or op is self.result
            if not bound:
                raise ValueError("Bind this operation to this job's receipt")
        return self


def validate_data(value: Any, schema: Data | None) -> None:
    # Never allow a remote tool's schema to cause a network lookup.
    if schema and not Draft202012Validator(schema, registry=Registry()).is_valid(value):
        raise ValueError("Tool data does not match published schema")


def _output(detail: Data, path: str) -> Data:
    schema: Data = detail.get("output_schema") or {}
    for token in path[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if schema.get("type") == "array" and re.fullmatch(r"0|[1-9][0-9]*", key):
            schema = schema.get("items") or {}
        elif key in schema.get("properties", {}):
            schema = schema["properties"][key]
        elif schema.get("additionalProperties") is False:
            raise ValueError("Unknown response field")
        else:
            return {}
    return schema


def preflight(
    job: StartToolJob, catalog: dict[str, Data], *, submit_args: Data | None = None
) -> None:
    submit = catalog[job.submit.tool]
    observe = catalog[job.observe.tool]
    remote_type = _output(submit, job.submit.remote_id).get("type")
    if isinstance(remote_type, str) and remote_type not in {"integer", "string", "number"}:
        raise ValueError("Expected a string or integer ticket")
    status = _output(observe, job.observe.state)
    for group in (
        job.observe.pending,
        job.observe.success,
        job.observe.failure,
        job.observe.cancelled,
    ):
        for state in group:
            validate_data(state, status)
    if isinstance(job.result, InlineResult):
        _output(observe, job.result.pointer)
    for op in job.operations():
        schema = catalog[op.tool].get("input_schema") or {}
        if op is job.submit:
            validate_data(submit_args if submit_args is not None else op.args, schema)
            continue
        if set(schema.get("required", [])) - op.args.keys():
            raise ValueError("Missing required argument")
        for key, raw in op.args.items():
            properties = schema.get("properties", {})
            if key not in properties and schema.get("additionalProperties") is False:
                raise ValueError("Unknown argument")
            value = _argument(raw)
            if isinstance(value, Reference):
                source = submit if value.source == "submit" else observe
                actual = _output(source, value.pointer).get("type")
                expected = properties.get(key, {}).get("type")
                if (
                    isinstance(actual, str)
                    and isinstance(expected, str)
                    and actual != expected
                    and (actual, expected) != ("integer", "number")
                ):
                    raise ValueError("Incompatible argument type")
            else:
                validate_data(value, properties.get(key))


def mcp_data(raw: Data, schema: Data | None = None) -> Data:
    if raw.get("isError", False) is not False:
        raise ValueError("MCP operation failed")
    data = raw.get("structuredContent")
    if "structuredContent" not in raw:
        blocks = raw.get("content", [])
        if (
            not isinstance(blocks, list)
            or len(blocks) != 1
            or not isinstance(blocks[0], dict)
            or blocks[0].get("type") != "text"
            or not isinstance(blocks[0].get("text"), str)
        ):
            raise ValueError("Expected one JSON result")
        data = json.loads(blocks[0]["text"])
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    validate_data(data, schema)
    return data
