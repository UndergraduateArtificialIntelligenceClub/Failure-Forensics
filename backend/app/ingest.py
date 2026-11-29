"""Batch trace, span, and link ingestion router for POST /v1/ingest/batch (KAN-39)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, status

from app.config import Settings
from app.ingest_models import (
    BatchIngestRequest,
    BatchIngestResponse,
    LinkPayload,
    SpanPayload,
    TracePayload,
)

router = APIRouter(tags=["ingestion"])


def _connect_db() -> psycopg.Connection[Any]:
    """Open a PostgreSQL connection using application Settings."""
    settings = Settings()
    password = (
        settings.postgres_password.get_secret_value()
        if settings.postgres_password is not None
        else None
    )
    return psycopg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        dbname=settings.postgres_db,
        user=settings.postgres_user,
        password=password,
    )


def _resolve_project_id(x_project_id: str | None = Header(default=None)) -> uuid.UUID:
    """Resolve and validate the project UUID (replace with API-key auth lookup when ready)."""
    if not x_project_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing project context",
        )
    try:
        return uuid.UUID(x_project_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid project ID",
        ) from exc


def _upsert_traces(
    cur: psycopg.Cursor[Any],
    project_id: uuid.UUID,
    traces: list[TracePayload],
    spans: list[SpanPayload],
) -> int:
    """Ensure trace rows exist with valid project_id and non-null started_at."""
    trace_map: dict[str, dict[str, Any]] = {}
    fallback_time = datetime.now(UTC)

    for span in spans:
        trace_map.setdefault(
            span.trace_id,
            {
                "id": span.trace_id,
                "project_id": project_id,
                "name": None,
                "started_at": span.started_at,
                "ended_at": span.ended_at,
                "status": "incomplete",
                "health": "unknown",
                "root_span_id": None,
                "total_latency_ms": None,
                "total_input_tokens": None,
                "total_output_tokens": None,
                "estimated_cost_usd": None,
                "pipeline_version": None,
                "git_commit": None,
                "tags": {},
                "feedback_status": "none",
                "error_type": None,
                "error_message": None,
            },
        )

    for trace in traces:
        existing = trace_map.get(trace.trace_id, {})
        started_at = trace.started_at or existing.get("started_at") or fallback_time
        ended_at = trace.ended_at if trace.ended_at is not None else existing.get("ended_at")
        if ended_at is not None and ended_at < started_at:
            ended_at = started_at

        trace_map[trace.trace_id] = {
            **existing,
            "id": trace.trace_id,
            "project_id": project_id,
            "name": trace.name if trace.name is not None else existing.get("name"),
            "started_at": started_at,
            "ended_at": ended_at,
            "status": trace.status if trace.status in {"ok", "error", "incomplete"} else "incomplete",
            "health": existing.get("health", "unknown"),
            "root_span_id": existing.get("root_span_id"),
            "total_latency_ms": (
                trace.latency_ms
                if trace.latency_ms is not None
                else existing.get("total_latency_ms")
            ),
            "total_input_tokens": existing.get("total_input_tokens"),
            "total_output_tokens": existing.get("total_output_tokens"),
            "estimated_cost_usd": existing.get("estimated_cost_usd"),
            "pipeline_version": (
                trace.pipeline_version
                if trace.pipeline_version is not None
                else existing.get("pipeline_version")
            ),
            "git_commit": existing.get("git_commit"),
            "tags": {**existing.get("tags", {}), **trace.tags},
            "feedback_status": existing.get("feedback_status", "none"),
            "error_type": trace.error.type if trace.error else existing.get("error_type"),
            "error_message": (
                trace.error.message if trace.error else existing.get("error_message")
            ),
        }

    if not trace_map:
        return 0

    rows = [
        (
            item["id"],
            item["project_id"],
            None,
            item["name"],
            item["started_at"],
            item["ended_at"],
            item["status"],
            item["health"],
            item["root_span_id"],
            item["total_latency_ms"],
            item["total_input_tokens"],
            item["total_output_tokens"],
            item["estimated_cost_usd"],
            item["pipeline_version"],
            item["git_commit"],
            json.dumps(item["tags"]),
            item["feedback_status"],
            item["error_type"],
            item["error_message"],
        )
        for item in trace_map.values()
    ]

    cur.executemany(
        """
        INSERT INTO traces (
            id,
            project_id,
            external_trace_id,
            name,
            started_at,
            ended_at,
            status,
            health,
            root_span_id,
            total_latency_ms,
            total_input_tokens,
            total_output_tokens,
            estimated_cost_usd,
            pipeline_version,
            git_commit,
            tags,
            feedback_status,
            error_type,
            error_message
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s
        )
        ON CONFLICT (id) DO UPDATE SET
            name = COALESCE(EXCLUDED.name, traces.name),
            started_at = LEAST(traces.started_at, EXCLUDED.started_at),
            ended_at = CASE
                WHEN EXCLUDED.ended_at IS NULL THEN traces.ended_at
                WHEN traces.ended_at IS NULL THEN EXCLUDED.ended_at
                ELSE GREATEST(traces.ended_at, EXCLUDED.ended_at)
            END,
            status = CASE
                WHEN EXCLUDED.status = 'incomplete' AND traces.status != 'incomplete' THEN traces.status
                ELSE EXCLUDED.status
            END,
            total_latency_ms = COALESCE(EXCLUDED.total_latency_ms, traces.total_latency_ms),
            pipeline_version = COALESCE(EXCLUDED.pipeline_version, traces.pipeline_version),
            tags = traces.tags || EXCLUDED.tags,
            error_type = COALESCE(EXCLUDED.error_type, traces.error_type),
            error_message = COALESCE(EXCLUDED.error_message, traces.error_message)
        WHERE traces.project_id = EXCLUDED.project_id
        """,
        rows,
    )
    return len(rows)


def _upsert_spans(cur: psycopg.Cursor[Any], spans: list[SpanPayload]) -> int:
    """Idempotently upsert spans against composite PK (trace_id, id)."""
    if not spans:
        return 0

    deduped: dict[tuple[str, str], SpanPayload] = {
        (span.trace_id, span.span_id): span for span in spans
    }
    rows = []
    for span in deduped.values():
        started_at = span.started_at or datetime.now(UTC)
        ended_at = span.ended_at if (span.ended_at is not None and span.ended_at >= started_at) else started_at
        latency_ms = span.latency_ms if (span.latency_ms is not None and span.latency_ms >= 0) else 0.0
        parent_span_id = (
            span.parent_span_id if span.parent_span_id != span.span_id else None
        )
        span_type = (
            span.type
            if span.type
            in {
                "llm",
                "retrieval",
                "reranker",
                "tool",
                "agent",
                "transform",
                "guardrail",
                "custom",
            }
            else "custom"
        )
        span_status = (
            span.status
            if span.status in {"ok", "error", "timeout", "cancelled"}
            else "ok"
        )

        rows.append(
            (
                span.trace_id,
                span.span_id,
                parent_span_id,
                span.name,
                span.component_key,
                span_type,
                span.started_at,
                ended_at,
                latency_ms,
                span_status,
                span.input_ref,
                span.output_ref,
                span.prompt_ref,
                span.raw_response_ref,
                span.model_provider,
                span.model_name,
                span.prompt_version,
                span.component_version,
                span.input_tokens,
                span.output_tokens,
                span.estimated_cost_usd,
                span.error.message if span.error else None,
                json.dumps(span.attributes),
            )
        )

    cur.executemany(
        """
        INSERT INTO spans (
            trace_id,
            id,
            parent_span_id,
            name,
            component_key,
            type,
            started_at,
            ended_at,
            latency_ms,
            status,
            input_ref,
            output_ref,
            prompt_ref,
            raw_response_ref,
            model_provider,
            model_name,
            prompt_version,
            component_version,
            input_tokens,
            output_tokens,
            estimated_cost_usd,
            error_message,
            attributes
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s::jsonb
        )
        ON CONFLICT (trace_id, id) DO UPDATE SET
            parent_span_id = COALESCE(EXCLUDED.parent_span_id, spans.parent_span_id),
            name = EXCLUDED.name,
            component_key = COALESCE(EXCLUDED.component_key, spans.component_key),
            type = EXCLUDED.type,
            started_at = LEAST(spans.started_at, EXCLUDED.started_at),
            ended_at = GREATEST(spans.ended_at, EXCLUDED.ended_at),
            latency_ms = EXCLUDED.latency_ms,
            status = EXCLUDED.status,
            input_ref = COALESCE(EXCLUDED.input_ref, spans.input_ref),
            output_ref = COALESCE(EXCLUDED.output_ref, spans.output_ref),
            prompt_ref = COALESCE(EXCLUDED.prompt_ref, spans.prompt_ref),
            raw_response_ref = COALESCE(EXCLUDED.raw_response_ref, spans.raw_response_ref),
            model_provider = COALESCE(EXCLUDED.model_provider, spans.model_provider),
            model_name = COALESCE(EXCLUDED.model_name, spans.model_name),
            prompt_version = COALESCE(EXCLUDED.prompt_version, spans.prompt_version),
            component_version = COALESCE(EXCLUDED.component_version, spans.component_version),
            input_tokens = COALESCE(EXCLUDED.input_tokens, spans.input_tokens),
            output_tokens = COALESCE(EXCLUDED.output_tokens, spans.output_tokens),
            estimated_cost_usd = COALESCE(EXCLUDED.estimated_cost_usd, spans.estimated_cost_usd),
            error_message = COALESCE(EXCLUDED.error_message, spans.error_message),
            attributes = spans.attributes || EXCLUDED.attributes
        """,
        rows,
    )
    return len(rows)


def _upsert_links(
    cur: psycopg.Cursor[Any],
    links: list[LinkPayload],
    spans: list[SpanPayload],
) -> int:
    """Idempotently upsert span links against composite PK (trace_id, from_span_id, to_span_id, relation)."""
    if not links:
        return 0

    span_to_trace: dict[str, str] = {span.span_id: span.trace_id for span in spans}
    deduped: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = {}

    for link in links:
        trace_id = span_to_trace.get(link.from_span_id) or span_to_trace.get(link.to_span_id)
        if not trace_id or link.from_span_id == link.to_span_id:
            continue
        relation = (
            link.relation
            if link.relation in {"consumes_output_of", "retries", "follows"}
            else "follows"
        )
        key = (trace_id, link.from_span_id, link.to_span_id, relation)
        deduped[key] = key

    rows = list(deduped.values())
    if not rows:
        return 0

    cur.executemany(
        """
        INSERT INTO span_links (trace_id, from_span_id, to_span_id, relation)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (trace_id, from_span_id, to_span_id, relation) DO NOTHING
        """,
        rows,
    )
    return len(rows)


@router.post("/v1/ingest/batch", response_model=BatchIngestResponse)
def ingest_batch(
    payload: BatchIngestRequest,
    project_id: Annotated[uuid.UUID, Depends(_resolve_project_id)],
) -> BatchIngestResponse:
    """Ingest a batch of traces, spans, and links idempotently within one transaction."""
    try:
        with _connect_db() as conn, conn.transaction(), conn.cursor() as cur:
            traces_upserted = _upsert_traces(cur, project_id, payload.traces, payload.spans)
            spans_upserted = _upsert_spans(cur, payload.spans)
            links_upserted = _upsert_links(cur, payload.links, payload.spans)
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database ingestion failed",
        ) from exc

    return BatchIngestResponse(
        status="ok",
        traces_upserted=traces_upserted,
        spans_upserted=spans_upserted,
        links_upserted=links_upserted,
    )
