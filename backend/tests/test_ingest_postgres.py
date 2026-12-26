"""End-to-end ingestion test on real PostgreSQL (KAN-39 + KAN-41).

Creates a project and API key, sends a batch in the KAN-35 contract shape
(spans and links nested in each trace) with the key as a Bearer token, and
checks that every row is stored and that a revoked key is refused.
"""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer

from app.auth import require_management_user
from app.database import get_session
from app.main import app


@pytest.fixture(scope="module")
def postgres() -> Iterator[PostgresContainer]:
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as container:
        engine = create_engine(container.get_connection_url(), hide_parameters=True)
        try:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            with engine.connect() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
        finally:
            engine.dispose()
        yield container


@pytest.fixture
def client(
    postgres: PostgresContainer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    # app.ingest._connect_db reads these through Settings.
    monkeypatch.setenv("POSTGRES_HOST", postgres.get_container_host_ip())
    monkeypatch.setenv("POSTGRES_PORT", str(postgres.get_exposed_port(5432)))
    monkeypatch.setenv("POSTGRES_DB", postgres.dbname)
    monkeypatch.setenv("POSTGRES_USER", postgres.username)
    monkeypatch.setenv("POSTGRES_PASSWORD", postgres.password)

    engine: Engine = create_engine(postgres.get_connection_url(), hide_parameters=True)

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[require_management_user] = lambda: "alice"
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(require_management_user, None)
        engine.dispose()


def _contract_batch(trace_id: str) -> dict[str, object]:
    return {
        "traces": [
            {
                "trace_id": trace_id,
                "project": "demo",
                "name": "document-pipeline",
                "started_at": "2026-11-28T10:00:00Z",
                "ended_at": "2026-11-28T10:00:03Z",
                "latency_ms": 3000,
                "spans": [
                    {
                        "trace_id": trace_id,
                        "span_id": f"{trace_id[:15]}1",
                        "name": "extract",
                        "type": "tool",
                        "component_key": "extract",
                        "started_at": "2026-11-28T10:00:00Z",
                        "ended_at": "2026-11-28T10:00:01Z",
                        "latency_ms": 1000,
                    },
                    {
                        "trace_id": trace_id,
                        "span_id": f"{trace_id[:15]}2",
                        "parent_span_id": f"{trace_id[:15]}1",
                        "name": "summarize",
                        "type": "llm",
                        "component_key": "summarize",
                        "started_at": "2026-11-28T10:00:01Z",
                        "ended_at": "2026-11-28T10:00:03Z",
                        "latency_ms": 2000,
                    },
                ],
                "links": [
                    {
                        "from_span_id": f"{trace_id[:15]}1",
                        "to_span_id": f"{trace_id[:15]}2",
                    }
                ],
            }
        ]
    }


def test_sdk_shaped_batch_with_api_key_is_stored(
    client: TestClient, postgres: PostgresContainer
) -> None:
    project = client.post("/v1/projects", json={"name": "Demo", "retention_days": 30})
    assert project.status_code == 201
    project_id = project.json()["id"]
    key = client.post(f"/v1/projects/{project_id}/api-keys")
    assert key.status_code == 201
    headers = {"Authorization": f"Bearer {key.json()['api_key']}"}
    trace_id = uuid4().hex

    first = client.post(
        "/v1/ingest/batch", json=_contract_batch(trace_id), headers=headers
    )
    assert first.status_code == 200, first.text
    assert first.json()["spans_upserted"] == 2
    assert first.json()["trace_ids"] == [trace_id]

    # Idempotent: the same batch again stores nothing new.
    again = client.post(
        "/v1/ingest/batch", json=_contract_batch(trace_id), headers=headers
    )
    assert again.status_code == 200

    dsn = postgres.get_connection_url().replace(
        "postgresql+psycopg://", "postgresql://"
    )
    with psycopg.connect(dsn) as conn:
        trace_row = conn.execute(
            "SELECT project_id::text FROM traces WHERE id = %s", (trace_id,)
        ).fetchone()
        span_count = conn.execute(
            "SELECT count(*) FROM spans WHERE trace_id = %s", (trace_id,)
        ).fetchone()
        link_count = conn.execute(
            "SELECT count(*) FROM span_links WHERE trace_id = %s", (trace_id,)
        ).fetchone()
    assert trace_row == (project_id,)
    assert span_count == (2,)
    assert link_count == (1,)

    # Revoking the key blocks the next ingestion request.
    revoked = client.delete(f"/v1/projects/{project_id}/api-keys/{key.json()['id']}")
    assert revoked.status_code == 204
    blocked = client.post(
        "/v1/ingest/batch", json=_contract_batch(uuid4().hex), headers=headers
    )
    assert blocked.status_code == 401


def test_oversized_ids_are_rejected_with_422_not_503(client: TestClient) -> None:
    project_id = client.post(
        "/v1/projects", json={"name": "Demo", "retention_days": 30}
    ).json()["id"]
    token = client.post(f"/v1/projects/{project_id}/api-keys").json()["api_key"]
    batch = _contract_batch(uuid4().hex)
    batch["traces"][0]["spans"][0]["span_id"] = "a" * 17  # type: ignore[index]
    response = client.post(
        "/v1/ingest/batch", json=batch, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 422


def test_ingest_without_api_key_is_refused(client: TestClient) -> None:
    response = client.post("/v1/ingest/batch", json=_contract_batch(uuid4().hex))
    assert response.status_code == 401
