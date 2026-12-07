"""PostgreSQL persistence models for projects, credentials, and trace graphs.

Ingestion receives a trace in batches (up to 100 spans or 1 s), so a child span,
a trace's root span reference, or a span link can be committed before the span
it names. Span-to-span references (``parent_span_id``, ``root_span_id`` and the
link endpoints) are therefore plain columns validated during trace assembly
(KAN-52), not foreign keys. Ownership is enforced by foreign keys to ``traces``,
which cascade so that deleting a trace or project removes its spans and links.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    TypeDecorator,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class RedactedStr(str):
    """A string whose ``repr`` hides its value.

    SQLAlchemy logs bound parameters and DEBUG result rows with ``repr``, so
    credential material held in this type never reaches those logs. ``str()``,
    comparison and database adaptation still see the real value.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "'<redacted>'"


class RedactedText(TypeDecorator[str]):
    """``TEXT`` column whose values are ``RedactedStr`` in and out of the driver."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else RedactedStr(value)

    def process_result_value(self, value: str | None, dialect: Dialect) -> str | None:
        return None if value is None else RedactedStr(value)


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint(
            "capture_policy IN ('metadata-only', 'sampled', 'full')",
            name="ck_projects_capture_policy",
        ),
        CheckConstraint("retention_days > 0", name="ck_projects_retention_days"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(Text)
    owner_user_id: Mapped[str] = mapped_column(Text)
    capture_policy: Mapped[str] = mapped_column(Text, server_default="metadata-only")
    retention_days: Mapped[int]


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (Index("ix_api_keys_project_id", "project_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    prefix: Mapped[str] = mapped_column(Text)
    # Argon2id hash of the token secret; RedactedText keeps it out of SQL logs.
    key_hash: Mapped[str] = mapped_column(RedactedText)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Trace(Base):
    __tablename__ = "traces"
    __table_args__ = (
        CheckConstraint("id ~ '^[0-9a-f]{32}$'", name="ck_traces_id_format"),
        CheckConstraint(
            "status IN ('ok', 'error', 'incomplete')", name="ck_traces_status"
        ),
        CheckConstraint(
            "health IN ('healthy', 'degraded', 'failed', 'unknown')",
            name="ck_traces_health",
        ),
        CheckConstraint(
            "feedback_status IN ('none', 'flagged', 'reviewed')",
            name="ck_traces_feedback_status",
        ),
        CheckConstraint("ended_at >= started_at", name="ck_traces_timing"),
        Index("ix_traces_project_id_started_at", "project_id", "started_at"),
        Index("ix_traces_started_at", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    external_trace_id: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, server_default="incomplete")
    health: Mapped[str] = mapped_column(Text, server_default="unknown")
    root_span_id: Mapped[str | None] = mapped_column(String(16))
    total_latency_ms: Mapped[float | None] = mapped_column(Double)
    total_input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    total_output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    pipeline_version: Mapped[str | None] = mapped_column(Text)
    git_commit: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[dict[str, str]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    feedback_status: Mapped[str] = mapped_column(Text, server_default="none")
    error_type: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)


class Span(Base):
    __tablename__ = "spans"
    __table_args__ = (
        CheckConstraint("id ~ '^[0-9a-f]{16}$'", name="ck_spans_id_format"),
        CheckConstraint("parent_span_id <> id", name="ck_spans_not_own_parent"),
        CheckConstraint(
            "type IN ('llm', 'retrieval', 'reranker', 'tool', 'agent', "
            "'transform', 'guardrail', 'custom')",
            name="ck_spans_type",
        ),
        CheckConstraint(
            "status IN ('ok', 'error', 'timeout', 'cancelled')", name="ck_spans_status"
        ),
        CheckConstraint(
            "ended_at >= started_at AND latency_ms >= 0", name="ck_spans_timing"
        ),
        CheckConstraint("input_tokens >= 0", name="ck_spans_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="ck_spans_output_tokens"),
        CheckConstraint("estimated_cost_usd >= 0", name="ck_spans_cost"),
        Index("ix_spans_trace_id_started_at", "trace_id", "started_at"),
    )

    trace_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "traces.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"
        ),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    parent_span_id: Mapped[str | None] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(Text)
    component_key: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(Text, server_default="custom")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    latency_ms: Mapped[float] = mapped_column(Double)
    status: Mapped[str] = mapped_column(Text, server_default="ok")
    input_ref: Mapped[str | None] = mapped_column(Text)
    output_ref: Mapped[str | None] = mapped_column(Text)
    prompt_ref: Mapped[str | None] = mapped_column(Text)
    raw_response_ref: Mapped[str | None] = mapped_column(Text)
    model_provider: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    component_version: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    error_type: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    attributes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )


class SpanLink(Base):
    __tablename__ = "span_links"
    __table_args__ = (
        CheckConstraint("from_span_id <> to_span_id", name="ck_span_links_not_self"),
        CheckConstraint(
            "relation IN ('consumes_output_of', 'retries', 'follows')",
            name="ck_span_links_relation",
        ),
        Index("ix_span_links_trace_id_to_span_id", "trace_id", "to_span_id"),
    )

    trace_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "traces.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"
        ),
        primary_key=True,
    )
    from_span_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    to_span_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    relation: Mapped[str] = mapped_column(
        Text, primary_key=True, server_default="consumes_output_of"
    )
