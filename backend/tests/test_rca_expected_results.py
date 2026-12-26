"""Expected RCA results for every fixture (KAN-45).

``test_rca_matches_fixture`` runs the RCA engine on each fixture with each
version and compares the result with the fixture's ``expected`` block.

Until the engine exists, ``analyze_trace`` raises ``NotImplementedError`` and
these tests report as xfail. As soon as RCA v0 (KAN-59) or v1 (KAN-81) is
implemented, the matching cases start asserting with no change here.

Cases where a fixture needs a later version than the one under test (most
fixtures under v0) are marked ``xfail(strict=True)``. If v0 ever gets one of
them right, the test fails as XPASS, which means the fixture's
``min_rca_version`` should be lowered.

The second half tests ``compare`` itself, so a broken comparison can't make
the engine look correct.
"""

from dataclasses import replace

import pytest
from rca_fixture_support import (
    RcaFixture,
    compare,
    expected_result,
    load_fixtures,
)

from app.detection.taxonomy import FailureCategory, FailureFamily
from app.forensics.rca import (
    LinkSource,
    RcaResult,
    RcaStatus,
    RcaVersion,
    SpanRole,
    analyze_trace,
)

FIXTURES = load_fixtures()
BY_ID = {f.fixture_id: f for f in FIXTURES}
DEMO = BY_ID["rag-01-reranker-demotes-relevant-doc"]
HEALTHY = BY_ID["rag-05-healthy"]


def engine_cases() -> list[object]:
    cases: list[object] = []
    for fixture in FIXTURES:
        for version in RcaVersion:
            marks = []
            if not fixture.applies_to(version):
                marks.append(
                    pytest.mark.xfail(
                        strict=True,
                        reason=(
                            f"{fixture.fixture_id} needs RCA "
                            f"{fixture.expected.min_rca_version.value}"
                        ),
                    )
                )
            cases.append(
                pytest.param(
                    fixture,
                    version,
                    marks=marks,
                    id=f"{fixture.fixture_id}-{version.value}",
                )
            )
    return cases


@pytest.mark.parametrize(("fixture", "version"), engine_cases())
def test_rca_matches_fixture(fixture: RcaFixture, version: RcaVersion) -> None:
    try:
        result = analyze_trace(fixture.trace, version=version)
    except NotImplementedError as exc:
        pytest.xfail(str(exc))

    problems = compare(fixture, result, version)

    assert not problems, f"{fixture.fixture_id} under RCA {version.value}:\n" + (
        "\n".join(f"  - {p}" for p in problems)
    )


# --------------------------------------------------------- compare() itself


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.fixture_id)
@pytest.mark.parametrize("version", list(RcaVersion), ids=lambda v: v.value)
def test_the_expected_result_passes_its_own_check(
    fixture: RcaFixture, version: RcaVersion
) -> None:
    assert compare(fixture, expected_result(fixture), version) == []


def demo_with(**changes: object) -> RcaResult:
    return replace(expected_result(DEMO), **changes)  # type: ignore[arg-type]


def span_of(key: str) -> str:
    return DEMO.span_id_for(key)


WRONG_V1 = {
    "status": (demo_with(status=RcaStatus.INCONCLUSIVE), "status"),
    "root cause": (
        demo_with(
            root_cause_span_id=span_of("rag.retriever"),
            root_cause_component_key="rag.retriever",
        ),
        "root_cause_component",
    ),
    "family": (demo_with(failure_family=FailureFamily.MODEL), "failure_family"),
    "category": (
        demo_with(failure_category=FailureCategory.RETRIEVAL_MISS),
        "failure_category",
    ),
    "path order": (
        demo_with(
            propagation_path=tuple(reversed(expected_result(DEMO).propagation_path))
        ),
        "propagation_path",
    ),
    "path too short": (
        demo_with(propagation_path=expected_result(DEMO).propagation_path[:-1]),
        "propagation_path",
    ),
    "wrong role": (
        demo_with(
            span_roles={
                **expected_result(DEMO).span_roles,
                span_of("rag.generator"): SpanRole.PROPAGATED,
            }
        ),
        "span_roles",
    ),
    "missing role": (
        demo_with(
            span_roles={
                k: v
                for k, v in expected_result(DEMO).span_roles.items()
                if k != span_of("rag.retriever")
            }
        ),
        "span_roles",
    ),
    "link source": (demo_with(link_source=LinkSource.FALLBACK), "link_source"),
    "confidence too low": (demo_with(confidence=0.4), "confidence"),
    "confidence missing": (demo_with(confidence=None), "confidence"),
    "key does not match span": (
        demo_with(root_cause_component_key="rag.generator"),
        "does not match root_cause_span_id",
    ),
    "unknown root span": (
        demo_with(root_cause_span_id="ffffffffffffffff"),
        "<unknown span ffffffffffffffff>",
    ),
}


@pytest.mark.parametrize(("result", "field"), WRONG_V1.values(), ids=WRONG_V1.keys())
def test_v1_check_catches_each_kind_of_mistake(result: RcaResult, field: str) -> None:
    problems = compare(DEMO, result, RcaVersion.V1)

    assert problems, "compare() missed a wrong result"
    assert any(field in p for p in problems), problems


V0_IGNORES = {
    "category": demo_with(failure_category=FailureCategory.RETRIEVAL_MISS),
    "path": demo_with(propagation_path=()),
    "roles": demo_with(span_roles={}),
    "link source": demo_with(link_source=LinkSource.FALLBACK),
    "confidence": demo_with(confidence=0.01),
}


@pytest.mark.parametrize("result", V0_IGNORES.values(), ids=V0_IGNORES.keys())
def test_v0_check_looks_only_at_status_and_root_cause(result: RcaResult) -> None:
    assert compare(DEMO, result, RcaVersion.V0) == []


def test_v0_check_still_catches_a_wrong_root_cause() -> None:
    result = demo_with(
        root_cause_span_id=span_of("rag.context_builder"),
        root_cause_component_key="rag.context_builder",
    )

    problems = compare(DEMO, result, RcaVersion.V0)

    assert problems == [
        "root_cause_component: expected 'rag.reranker', got 'rag.context_builder'"
    ]


def test_no_failure_results_are_not_held_to_link_source_or_confidence() -> None:
    result = replace(expected_result(HEALTHY), link_source=None, confidence=None)

    assert compare(HEALTHY, result, RcaVersion.V1) == []


def test_healthy_fixture_rejects_an_invented_root_cause() -> None:
    generator = HEALTHY.span_id_for("rag.generator")
    result = replace(
        expected_result(HEALTHY),
        status=RcaStatus.DIAGNOSED,
        root_cause_span_id=generator,
        root_cause_component_key="rag.generator",
    )

    problems = compare(HEALTHY, result, RcaVersion.V1)

    assert any(p.startswith("status:") for p in problems)
    assert any(p.startswith("root_cause_component:") for p in problems)


def test_confidence_bounds_are_inclusive() -> None:
    low, high = DEMO.expected.confidence_range or (0.0, 0.0)

    assert compare(DEMO, demo_with(confidence=low), RcaVersion.V1) == []
    assert compare(DEMO, demo_with(confidence=high), RcaVersion.V1) == []
