"""Unit tests for POST /v1/ingest/batch endpoints (KAN-39):
Validates batch telemetry ingestion behavior, authentication header enforcement,
Pydantic schema validation, and database error handling without requiring a live
PostgreSQL instance."""

import time
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth import require_ingestion_project
from app.main import app

AUTH_HEADERS = {"Authorization": "Bearer test-key"}


@pytest.fixture
def client():
    """Provides a fresh FastAPI TestClient instance."""
    return TestClient(app)


@pytest.fixture
def valid_project_id():
    """Stub API-key auth: any Bearer token resolves to this project (see test_ingest_postgres.py for the real check)."""
    project_id = uuid.uuid4()
    app.dependency_overrides[require_ingestion_project] = lambda: project_id
    yield str(project_id)
    app.dependency_overrides.pop(require_ingestion_project, None)


@pytest.fixture
def valid_payload():
    return {
        "traces": [
            {
                "trace_id": uuid.uuid4().hex,
                "name": "test-trace",
                "status_code": "OK",
            }
        ],
        "spans": [
            {
                "span_id": uuid.uuid4().hex[:16],
                "trace_id": uuid.uuid4().hex,
                "name": "test-span",
                "start_time": "2026-11-28T10:00:00Z",
                "end_time": "2026-11-28T10:00:01Z",
            }
        ],
        "links": [],
    }


def test_ingest_batch_missing_auth_header(client, valid_payload):
    """Rejects request with 401 when no Bearer API key is sent."""
    response = client.post("/v1/ingest/batch", json=valid_payload)
    assert response.status_code == 401


def test_ingest_batch_invalid_payload(client, valid_project_id, monkeypatch):
    """Rejects malformed payload types with 422 Unprocessable Entity."""
    monkeypatch.setattr(
        "app.main._connect_db",
        lambda: (_ for _ in ()).throw(AssertionError("DB should not be called on 422")),
    )
    headers = AUTH_HEADERS
    response = client.post(
        "/v1/ingest/batch",
        json={"traces": "not-a-list"},
        headers=headers,
    )
    assert response.status_code == 422


def test_ingest_batch_success(client, valid_project_id, valid_payload, monkeypatch):
    """Verifies successful batch ingestion and response payload when DB connection succeeds."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()

    # Set up context manager returns for DB connection and transaction
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.transaction.return_value.__enter__.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    # Mock DB functions to simulate successful upserts
    monkeypatch.setattr("app.main._connect_db", lambda: mock_conn)
    monkeypatch.setattr(
        "app.main._upsert_traces", lambda cur, pid, traces, spans: len(traces)
    )
    monkeypatch.setattr("app.main._upsert_spans", lambda cur, spans: len(spans))
    monkeypatch.setattr("app.main._upsert_links", lambda cur, links, spans: len(links))

    headers = AUTH_HEADERS
    response = client.post("/v1/ingest/batch", json=valid_payload, headers=headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["traces_upserted"] == 1
    assert data["spans_upserted"] == 1
    assert data["links_upserted"] == 0


def test_ingest_batch_idempotency(client, valid_project_id, valid_payload, monkeypatch):
    """Verifies that processing the same batch twice executes safely and idempotently."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.transaction.return_value.__enter__.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    monkeypatch.setattr("app.main._connect_db", lambda: mock_conn)
    monkeypatch.setattr(
        "app.main._upsert_traces", lambda cur, pid, traces, spans: len(traces)
    )
    monkeypatch.setattr("app.main._upsert_spans", lambda cur, spans: len(spans))
    monkeypatch.setattr("app.main._upsert_links", lambda cur, links, spans: len(links))

    headers = AUTH_HEADERS

    # First ingestion
    response1 = client.post("/v1/ingest/batch", json=valid_payload, headers=headers)
    assert response1.status_code == 200

    # Second identical ingestion
    response2 = client.post("/v1/ingest/batch", json=valid_payload, headers=headers)
    assert response2.status_code == 200
    assert response2.json() == response1.json()


def test_ingest_batch_spans_before_trace(client, valid_project_id, monkeypatch):
    """Verifies that spans referencing a trace are accepted even if traces list is empty or out of order."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.transaction.return_value.__enter__.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    monkeypatch.setattr("app.main._connect_db", lambda: mock_conn)
    monkeypatch.setattr(
        "app.main._upsert_traces", lambda cur, pid, traces, spans: len(spans)
    )
    monkeypatch.setattr("app.main._upsert_spans", lambda cur, spans: len(spans))
    monkeypatch.setattr("app.main._upsert_links", lambda cur, links, spans: 0)

    # Spans arrive, but traces array is empty
    out_of_order_payload = {
        "traces": [],
        "spans": [
            {
                "span_id": uuid.uuid4().hex[:16],
                "trace_id": uuid.uuid4().hex,
                "name": "early-span",
                "start_time": "2026-11-28T10:00:00Z",
                "end_time": "2026-11-28T10:00:01Z",
            }
        ],
        "links": [],
    }

    headers = AUTH_HEADERS
    response = client.post(
        "/v1/ingest/batch", json=out_of_order_payload, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["spans_upserted"] == 1


def test_ingest_batch_performance_100_spans(client, valid_project_id, monkeypatch):
    """Verifies response time is under 200ms for a batch of 100 spans."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.transaction.return_value.__enter__.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    monkeypatch.setattr("app.main._connect_db", lambda: mock_conn)
    monkeypatch.setattr("app.main._upsert_traces", lambda cur, pid, traces, spans: 1)
    monkeypatch.setattr("app.main._upsert_spans", lambda cur, spans: 100)
    monkeypatch.setattr("app.main._upsert_links", lambda cur, links, spans: 0)

    trace_id = uuid.uuid4().hex
    spans = [
        {
            "span_id": uuid.uuid4().hex[:16],
            "trace_id": trace_id,
            "name": f"span-{i}",
            "start_time": "2026-11-28T10:00:00Z",
            "end_time": "2026-11-28T10:00:01Z",
        }
        for i in range(100)
    ]
    payload = {
        "traces": [{"trace_id": trace_id, "name": "perf-trace"}],
        "spans": spans,
        "links": [],
    }

    headers = AUTH_HEADERS

    start_time = time.perf_counter()
    response = client.post("/v1/ingest/batch", json=payload, headers=headers)
    duration_ms = (time.perf_counter() - start_time) * 1000

    assert response.status_code == 200
    assert duration_ms < 200


def test_ingest_batch_accepts_contract_nested_spans(
    client, valid_project_id, monkeypatch
):
    """Accepts the KAN-35 contract shape, where spans and links sit inside each trace."""
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.transaction.return_value.__enter__.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = MagicMock()

    seen: dict[str, list] = {}

    def fake_spans(cur, spans):
        seen["spans"] = spans
        return len(spans)

    def fake_links(cur, links, spans):
        seen["links"] = links
        return len(links)

    monkeypatch.setattr("app.main._connect_db", lambda: mock_conn)
    monkeypatch.setattr(
        "app.main._upsert_traces", lambda cur, pid, traces, spans: len(traces)
    )
    monkeypatch.setattr("app.main._upsert_spans", fake_spans)
    monkeypatch.setattr("app.main._upsert_links", fake_links)

    trace_id = uuid.uuid4().hex
    payload = {
        "traces": [
            {
                "trace_id": trace_id,
                "project": "demo",
                "name": "pipeline",
                "started_at": "2026-11-28T10:00:00Z",
                "ended_at": "2026-11-28T10:00:02Z",
                "latency_ms": 2000,
                "spans": [
                    {
                        "trace_id": trace_id,
                        "span_id": "00000000000000a1",
                        "name": "extract",
                        "type": "tool",
                        "started_at": "2026-11-28T10:00:00Z",
                        "ended_at": "2026-11-28T10:00:01Z",
                        "latency_ms": 1000,
                    },
                    {
                        # trace_id omitted: inherited from the enclosing trace
                        "span_id": "00000000000000a2",
                        "name": "summarize",
                        "type": "llm",
                        "started_at": "2026-11-28T10:00:01Z",
                        "ended_at": "2026-11-28T10:00:02Z",
                        "latency_ms": 1000,
                    },
                ],
                "links": [
                    {
                        "from_span_id": "00000000000000a1",
                        "to_span_id": "00000000000000a2",
                    }
                ],
            }
        ]
    }

    response = client.post("/v1/ingest/batch", json=payload, headers=AUTH_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["spans_upserted"] == 2
    assert data["links_upserted"] == 1
    assert data["accepted"] == 1
    assert data["trace_ids"] == [trace_id]
    assert [s.span_id for s in seen["spans"]] == [
        "00000000000000a1",
        "00000000000000a2",
    ]
    assert all(s.trace_id == trace_id for s in seen["spans"])


def test_ingest_batch_rejects_nested_span_from_other_trace(client, valid_project_id):
    """A nested span must belong to the trace it is nested in."""
    payload = {
        "traces": [
            {
                "trace_id": "1" * 32,
                "spans": [
                    {"trace_id": "2" * 32, "span_id": "00000000000000a1", "name": "x"}
                ],
            }
        ]
    }
    response = client.post("/v1/ingest/batch", json=payload, headers=AUTH_HEADERS)
    assert response.status_code == 422
