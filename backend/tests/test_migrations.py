"""PostgreSQL integration tests for the KAN-40 schema, run on Testcontainers.

Each ingestion test commits every batch in its own transaction. Deferred foreign
keys are checked at each commit, so these tests prove that the documented
out-of-order arrivals (KAN-38 batching, KAN-39 "spans before trace accepted",
KAN-52 "missing parents flagged") can be stored.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, func, inspect, make_url, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer

from app.models import ApiKey, Base, Project, Span, SpanLink, Trace

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
APPLICATION_TABLES = {"projects", "api_keys", "traces", "spans", "span_links"}
INDEXES = {
    "api_keys": {"ix_api_keys_project_id": ["project_id"]},
    "traces": {
        "ix_traces_project_id_started_at": ["project_id", "started_at"],
        "ix_traces_started_at": ["started_at"],
    },
    "spans": {"ix_spans_trace_id_started_at": ["trace_id", "started_at"]},
    "span_links": {"ix_span_links_trace_id_to_span_id": ["trace_id", "to_span_id"]},
}
# Ownership foreign keys only: span-to-span references are validated at assembly.
FOREIGN_KEYS = {
    "projects": set(),
    "api_keys": {(("project_id",), "projects", ("id",), "CASCADE")},
    "traces": {(("project_id",), "projects", ("id",), "CASCADE")},
    "spans": {(("trace_id",), "traces", ("id",), "CASCADE")},
    "span_links": {(("trace_id",), "traces", ("id",), "CASCADE")},
}

TRACE_ID = "a" * 32
ROOT_ID = "1" * 16
CHILD_ID = "2" * 16
GRANDCHILD_ID = "3" * 16
T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def postgres() -> Iterator[PostgresContainer]:
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as container:
        yield container


@pytest.fixture
def engine(postgres: PostgresContainer) -> Iterator[Engine]:
    """A fresh, empty database in the shared container."""
    name = f"test_{uuid4().hex}"
    admin = create_engine(postgres.get_connection_url(), isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(postgres.get_connection_url()).set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def migrated(engine: Engine) -> Engine:
    run_alembic(engine, lambda config: command.upgrade(config, "head"))
    return engine


def run_alembic(engine: Engine, action: Callable[[Config], None]) -> None:
    config = Config(str(ALEMBIC_INI))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        action(config)


def test_initial_migration_round_trip(engine: Engine) -> None:
    assert inspect(engine).get_table_names() == []

    run_alembic(engine, lambda config: command.upgrade(config, "head"))
    assert_schema(engine)
    run_alembic(engine, command.check)
    assert_graph_lifecycle(engine)

    run_alembic(engine, lambda config: command.downgrade(config, "base"))
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}

    run_alembic(engine, lambda config: command.upgrade(config, "head"))
    assert_schema(engine)


def test_migration_matches_model_metadata(postgres: PostgresContainer) -> None:
    """The migrated schema and ``Base.metadata.create_all`` define the same tables."""
    admin = create_engine(postgres.get_connection_url(), isolation_level="AUTOCOMMIT")
    names = [f"test_{uuid4().hex}" for _ in range(2)]
    with admin.connect() as connection:
        for name in names:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(postgres.get_connection_url())
    migrated_engine, created_engine = (
        create_engine(url.set(database=name)) for name in names
    )
    try:
        run_alembic(migrated_engine, lambda config: command.upgrade(config, "head"))
        Base.metadata.create_all(created_engine)
        assert describe_schema(migrated_engine) == describe_schema(created_engine)
    finally:
        migrated_engine.dispose()
        created_engine.dispose()
        with admin.connect() as connection:
            for name in names:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def test_child_span_committed_before_its_parent(migrated: Engine) -> None:
    project_id = commit_project(migrated)

    with Session(migrated) as session, session.begin():
        ensure_trace(session, project_id, T0)
        session.add(make_span(GRANDCHILD_ID, parent=CHILD_ID, offset=2))
    with Session(migrated) as session, session.begin():
        session.add(make_span(CHILD_ID, parent=ROOT_ID, offset=1))
    with Session(migrated) as session, session.begin():
        session.add(make_span(ROOT_ID))

    with Session(migrated) as session:
        parents = dict(session.execute(select(Span.id, Span.parent_span_id)).all())
    assert parents == {ROOT_ID: None, CHILD_ID: ROOT_ID, GRANDCHILD_ID: CHILD_ID}


def test_missing_parent_can_be_stored_for_assembly_to_flag(migrated: Engine) -> None:
    project_id = commit_project(migrated)

    with Session(migrated) as session, session.begin():
        ensure_trace(session, project_id, T0)
        session.add(make_span(CHILD_ID, parent=ROOT_ID))

    with Session(migrated) as session:
        orphan = session.get(Span, (TRACE_ID, CHILD_ID))
        assert orphan is not None and orphan.parent_span_id == ROOT_ID
        assert session.get(Span, (TRACE_ID, ROOT_ID)) is None


def test_root_span_reference_committed_before_root_span(migrated: Engine) -> None:
    project_id = commit_project(migrated)

    with Session(migrated) as session, session.begin():
        session.add(
            Trace(
                id=TRACE_ID,
                project_id=project_id,
                started_at=T0,
                root_span_id=ROOT_ID,
            )
        )
    with Session(migrated) as session, session.begin():
        session.add(make_span(ROOT_ID))

    with Session(migrated) as session:
        assert session.scalar(select(Trace.root_span_id)) == ROOT_ID


def test_link_committed_before_either_endpoint(migrated: Engine) -> None:
    project_id = commit_project(migrated)

    with Session(migrated) as session, session.begin():
        ensure_trace(session, project_id, T0)
        session.add(
            SpanLink(trace_id=TRACE_ID, from_span_id=ROOT_ID, to_span_id=CHILD_ID)
        )
    with Session(migrated) as session, session.begin():
        session.add(make_span(CHILD_ID, parent=ROOT_ID, offset=1))
    with Session(migrated) as session, session.begin():
        session.add(make_span(ROOT_ID))

    with Session(migrated) as session:
        assert session.scalar(select(func.count()).select_from(SpanLink)) == 1
        assert session.scalar(select(func.count()).select_from(Span)) == 2


def test_spans_before_trace_metadata_use_a_minimal_trace_row(migrated: Engine) -> None:
    """KAN-39 can satisfy the span-to-trace FK by upserting a stub trace."""
    project_id = commit_project(migrated)

    with Session(migrated) as session, session.begin():
        ensure_trace(session, project_id, T0 + timedelta(milliseconds=5))
        session.add(make_span(CHILD_ID, parent=ROOT_ID, offset=5))
    with Session(migrated) as session:
        stub = session.get(Trace, TRACE_ID)
        assert stub is not None
        assert (stub.status, stub.health, stub.name) == ("incomplete", "unknown", None)

    with Session(migrated) as session, session.begin():
        upsert_trace_metadata(session, project_id)
        session.add(make_span(ROOT_ID))
        # A replayed stub must not overwrite the metadata that arrived first.
        ensure_trace(session, project_id, T0 + timedelta(milliseconds=5))

    with Session(migrated) as session:
        trace = session.get(Trace, TRACE_ID)
        assert trace is not None
        assert (trace.name, trace.status, trace.root_span_id) == (
            "rag-query",
            "ok",
            ROOT_ID,
        )
        assert (trace.started_at, trace.ended_at) == (T0, T0 + timedelta(seconds=1))


def test_span_without_any_trace_row_is_rejected(migrated: Engine) -> None:
    commit_project(migrated)

    with (
        pytest.raises(IntegrityError, match="spans_trace_id_fkey"),
        Session(migrated) as session,
        session.begin(),
    ):
        session.add(make_span(ROOT_ID))


def test_out_of_order_trace_cascades_with_trace_and_project(migrated: Engine) -> None:
    project_id = commit_project(migrated)
    other_trace_id = "b" * 32

    for trace_id in (TRACE_ID, other_trace_id):
        with Session(migrated) as session, session.begin():
            ensure_trace(session, project_id, T0, trace_id=trace_id)
            session.add(
                SpanLink(trace_id=trace_id, from_span_id=ROOT_ID, to_span_id=CHILD_ID)
            )
            session.add(make_span(CHILD_ID, parent=ROOT_ID, trace_id=trace_id))
        with Session(migrated) as session, session.begin():
            session.add(make_span(ROOT_ID, trace_id=trace_id))

    with Session(migrated) as session, session.begin():
        session.execute(delete(Trace).where(Trace.id == TRACE_ID))
    with Session(migrated) as session:
        for column in (Span.trace_id, SpanLink.trace_id):
            assert set(session.scalars(select(column))) == {other_trace_id}

    with Session(migrated) as session, session.begin():
        session.execute(delete(Project).where(Project.id == project_id))
    with Session(migrated) as session:
        for model in (ApiKey, Trace, Span, SpanLink):
            assert session.scalar(select(model).limit(1)) is None


def commit_project(engine: Engine) -> UUID:
    project_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Project(id=project_id, name="Demo", owner_user_id="o", retention_days=30)
        )
        session.flush()
        session.add(ApiKey(project_id=project_id, prefix="demo", key_hash="hash"))
    return project_id


def ensure_trace(
    session: Session,
    project_id: UUID,
    started_at: datetime,
    *,
    trace_id: str = TRACE_ID,
) -> None:
    """Create the minimal trace row a span batch needs, if it does not exist."""
    session.execute(
        insert(Trace)
        .values(id=trace_id, project_id=project_id, started_at=started_at)
        .on_conflict_do_nothing(index_elements=[Trace.id])
    )


def upsert_trace_metadata(session: Session, project_id: UUID) -> None:
    values = {
        "name": "rag-query",
        "started_at": T0,
        "ended_at": T0 + timedelta(seconds=1),
        "status": "ok",
        "root_span_id": ROOT_ID,
    }
    session.execute(
        insert(Trace)
        .values(id=TRACE_ID, project_id=project_id, **values)
        .on_conflict_do_update(index_elements=[Trace.id], set_=values)
    )


def make_span(
    span_id: str,
    *,
    parent: str | None = None,
    offset: int = 0,
    trace_id: str = TRACE_ID,
) -> Span:
    started_at = T0 + timedelta(milliseconds=offset)
    return Span(
        trace_id=trace_id,
        id=span_id,
        parent_span_id=parent,
        name=f"span-{span_id[0]}",
        started_at=started_at,
        ended_at=started_at,
        latency_ms=0,
    )


def assert_schema(engine: Engine) -> None:
    inspector = inspect(engine)
    assert set(inspector.get_table_names()) == APPLICATION_TABLES | {"alembic_version"}
    for table, expected in INDEXES.items():
        actual = {
            index["name"]: index["column_names"]
            for index in inspector.get_indexes(table)
        }
        assert actual == expected
    for table, expected_fks in FOREIGN_KEYS.items():
        actual_fks = {
            (
                tuple(fk["constrained_columns"]),
                fk["referred_table"],
                tuple(fk["referred_columns"]),
                fk["options"].get("ondelete"),
            )
            for fk in inspector.get_foreign_keys(table)
        }
        assert actual_fks == expected_fks


def describe_schema(engine: Engine) -> dict[str, object]:
    inspector = inspect(engine)
    tables = sorted(set(inspector.get_table_names()) - {"alembic_version"})
    return {
        table: {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"], c.get("default"))
                for c in inspector.get_columns(table)
            ],
            "pk": inspector.get_pk_constraint(table),
            "fks": sorted(
                str(sorted(fk.items())) for fk in inspector.get_foreign_keys(table)
            ),
            "indexes": sorted(
                str(sorted(ix.items())) for ix in inspector.get_indexes(table)
            ),
            "uniques": inspector.get_unique_constraints(table),
            "checks": sorted(
                (c["name"], c["sqltext"])
                for c in inspector.get_check_constraints(table)
            ),
        }
        for table in tables
    }


def assert_graph_lifecycle(engine: Engine) -> None:
    trace_id = "a" * 32
    root_id = "b" * 16
    child_id = "c" * 16
    started_at = datetime.now(UTC)

    with Session(engine) as session, session.begin():
        project = Project(name="Demo", owner_user_id="owner", retention_days=30)
        session.add(project)
        session.flush()
        session.add(ApiKey(project_id=project.id, prefix="demo", key_hash="test-hash"))
        session.add_all(
            [
                Span(
                    trace_id=trace_id,
                    id=child_id,
                    parent_span_id=root_id,
                    name="child",
                    started_at=started_at,
                    ended_at=started_at,
                    latency_ms=0,
                ),
                Span(
                    trace_id=trace_id,
                    id=root_id,
                    name="root",
                    started_at=started_at,
                    ended_at=started_at,
                    latency_ms=0,
                ),
            ]
        )
        session.flush()
        session.add(
            Trace(
                id=trace_id,
                project_id=project.id,
                root_span_id=root_id,
                started_at=started_at,
            )
        )
        session.add(
            SpanLink(trace_id=trace_id, from_span_id=root_id, to_span_id=child_id)
        )

    with Session(engine) as session, session.begin():
        session.execute(delete(Project))
        for model in (ApiKey, Trace, Span, SpanLink):
            assert session.scalar(select(model).limit(1)) is None
