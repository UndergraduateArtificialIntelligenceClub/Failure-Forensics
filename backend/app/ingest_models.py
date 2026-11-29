""" Pydantic request and response schemas for batch trace ingestion (KAN-39).

Defines payload models for POST /v1/ingest/batch aligned with the Python SDK's
Span, Trace, SpanLink, and ErrorDetails structures while allowing spans to be
ingested before their parent trace record exists.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _require_non_empty(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("must not be empty")
    return cleaned


class ErrorPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str
    message: str

    @field_validator("type", "message")
    @classmethod
    def check_non_empty(cls, v: str) -> str:
        return _require_non_empty(v)


class SpanPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    name: str
    type: str = "custom"
    component_key: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    latency_ms: float | None = Field(default=None, ge=0)
    status: str = "ok"
    input: Any = None
    output: Any = None
    input_ref: str | None = None
    output_ref: str | None = None
    prompt_ref: str | None = None
    raw_response_ref: str | None = None
    model_provider: str | None = None
    model_name: str | None = None
    prompt_version: str | None = None
    component_version: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    error: ErrorPayload | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("trace_id", "span_id", "name", "type")
    @classmethod
    def check_required_strings(cls, v: str) -> str:
        return _require_non_empty(v)

    @model_validator(mode="after")
    def validate_span_bounds(self) -> SpanPayload:
        if (
            self.started_at is not None
            and self.ended_at is not None
            and self.ended_at < self.started_at
        ):
            raise ValueError("ended_at must be at or after started_at")
        if self.parent_span_id is not None and self.parent_span_id == self.span_id:
            raise ValueError("a span cannot be its own parent")
        return self


class TracePayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    trace_id: str
    project: str | None = None
    name: str | None = None
    pipeline_version: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    latency_ms: float | None = Field(default=None, ge=0)
    status: str = "ok"
    error: ErrorPayload | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("trace_id")
    @classmethod
    def check_trace_id(cls, v: str) -> str:
        return _require_non_empty(v)

    @model_validator(mode="after")
    def validate_trace_bounds(self) -> TracePayload:
        if (
            self.started_at is not None
            and self.ended_at is not None
            and self.ended_at < self.started_at
        ):
            raise ValueError("ended_at must be at or after started_at")
        return self


class LinkPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    from_span_id: str
    to_span_id: str
    relation: str = "consumes_output_of"

    @field_validator("from_span_id", "to_span_id", "relation")
    @classmethod
    def check_link_fields(cls, v: str) -> str:
        return _require_non_empty(v)

    @model_validator(mode="after")
    def reject_self_link(self) -> LinkPayload:
        if self.from_span_id == self.to_span_id:
            raise ValueError("a span link cannot point to the same span")
        return self


class BatchIngestRequest(BaseModel):
    traces: list[TracePayload] = Field(default_factory=list)
    spans: list[SpanPayload] = Field(default_factory=list)
    links: list[LinkPayload] = Field(default_factory=list)


class BatchIngestResponse(BaseModel):
    status: str = "ok"
    traces_upserted: int
    spans_upserted: int
    links_upserted: int
