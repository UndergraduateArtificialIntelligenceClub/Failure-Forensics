"""RCA v0 on the hand-built fixtures (KAN-59).

``test_rca_expected_results.py`` checks v0 against each fixture's expected
answer, which v0 only reaches on rag-04 and rag-05. These tests pin down what
v0 returns on every fixture, including the ones it is not meant to solve, so a
change in its behaviour is noticed.
"""

import pytest
from rca_fixture_support import RcaFixture, load_fixtures

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.engine import OPERATIONAL_FAILURES
from app.forensics.rca import (
    LinkSource,
    RcaResult,
    RcaStatus,
    RcaVersion,
    SpanRole,
    analyze_trace,
)

FIXTURES = {f.fixture_id: f for f in load_fixtures()}
WITH_ERRORS = [
    f
    for f in FIXTURES.values()
    if any(s.status in OPERATIONAL_FAILURES for s in f.trace.spans)
]
SEMANTIC = [
    "doc-01-hallucinated-entity",
    "doc-02-summary-omits-amount",
    "rag-01-reranker-demotes-relevant-doc",
    "rag-02-relevant-doc-missing",
    "rag-03-topk-cutoff-drops-relevant-doc",
    "rag-06-reranker-demotes-no-links",
]


def v0(fixture: RcaFixture) -> RcaResult:
    return analyze_trace(fixture.trace, version=RcaVersion.V0)


def test_the_fixtures_with_explicit_errors_are_rag_04_and_doc_03() -> None:
    assert {f.fixture_id for f in WITH_ERRORS} == {
        "rag-04-retriever-timeout",
        "doc-03-schema-violation",
    }


@pytest.mark.parametrize("fixture", WITH_ERRORS, ids=lambda f: f.fixture_id)
def test_v0_returns_the_earliest_error_span(fixture: RcaFixture) -> None:
    """KAN-59 acceptance: earliest error span on fixtures with explicit errors.

    The root span is left out: it is the failed output, which can't be its own
    root cause, and in doc-03 it only errors because the exception bubbled up.
    It also starts first in wall-clock time while coming last in data flow.
    """
    errored = [
        s
        for s in fixture.trace.spans
        if s.status in OPERATIONAL_FAILURES and s.span_id != fixture.trace.root_span_id
    ]
    earliest = min(errored, key=lambda s: s.started_at)

    result = v0(fixture)

    assert result.status is RcaStatus.DIAGNOSED
    assert result.root_cause_span_id == earliest.span_id


def test_v0_solves_the_retriever_timeout() -> None:
    fixture = FIXTURES["rag-04-retriever-timeout"]

    result = v0(fixture)

    assert result.root_cause_component_key == "rag.retriever"
    assert result.failure_family is FailureFamily.PIPELINE
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.confidence == 1.0
    assert result.link_source is LinkSource.LINKS
    keys = [fixture.component_keys[s] for s in result.propagation_path]
    assert keys == [
        "rag.retriever",
        "rag.reranker",
        "rag.context_builder",
        "rag.generator",
        "rag.pipeline",
    ]
    roles = {fixture.component_keys[s]: r for s, r in result.span_roles.items()}
    assert roles["rag.query_rewrite"] is SpanRole.HEALTHY
    # v0 has no signals, so the steps that passed the empty result on are unknown.
    assert roles["rag.reranker"] is SpanRole.UNKNOWN


def test_v0_blames_where_the_schema_error_surfaced_not_where_it_started() -> None:
    """The known v0 limit: extraction caused it, summarization raised it."""
    fixture = FIXTURES["doc-03-schema-violation"]

    result = v0(fixture)

    assert result.root_cause_component_key == "doc.summarization"
    assert fixture.expected.root_cause_component == "doc.extraction"
    assert result.failure_category is None  # an error, not a timeout


def test_v0_finds_no_failure_in_the_healthy_trace() -> None:
    result = v0(FIXTURES["rag-05-healthy"])

    assert result.status is RcaStatus.NO_FAILURE
    assert set(result.span_roles.values()) == {SpanRole.HEALTHY}


@pytest.mark.parametrize("fixture_id", SEMANTIC)
def test_v0_is_inconclusive_on_semantic_failures(fixture_id: str) -> None:
    fixture = FIXTURES[fixture_id]

    result = v0(fixture)

    # Flagged, but nothing errored: v0 knows the output is bad, not why.
    assert result.status is RcaStatus.INCONCLUSIVE
    assert result.root_cause_span_id is None
    assert result.span_roles[fixture.trace.root_span_id] is SpanRole.FAILED_OUTPUT
    assert result.candidate_causes == ()
