"""Randomized property tests for RCA v0 (KAN-59).

Each seed builds a random trace with nested spans, random statuses (ok,
error, timeout, cancelled), messy links and random flags, then checks the
rules RCA v0 must always follow. Seeds are fixed, so a failure reproduces:
``pytest tests/test_rca_v0_properties.py -k "seed-42"``.
"""

import random
from datetime import UTC, datetime, timedelta

import pytest

from app.forensics.engine import OPERATIONAL_FAILURES, start_node, v0_badness
from app.forensics.graph import LINK_CONFIDENCE, DataFlowGraph, build_data_flow_graph
from app.forensics.rca import (
    LinkSource,
    RcaFlag,
    RcaLink,
    RcaParameters,
    RcaResult,
    RcaSpan,
    RcaStatus,
    RcaTrace,
    RcaVersion,
    SpanRole,
    analyze_trace,
)

SEEDS = range(300)
T0 = datetime(2026, 11, 28, tzinfo=UTC)
STATUSES = ["ok"] * 15 + ["error"] * 2 + ["timeout", "cancelled", "cancelled"]
PARAMS = RcaParameters()


def random_trace(seed: int) -> RcaTrace:
    rng = random.Random(seed)
    count = rng.randint(1, 20)
    spans: list[RcaSpan] = []
    for index in range(count):
        span_id = f"s{index:02d}"
        parent = None if index == 0 else spans[rng.randrange(index)].span_id
        start = rng.randint(0, 40) * 10
        spans.append(
            RcaSpan(
                span_id=span_id,
                parent_span_id=parent,
                component_key=f"test.c{index:02d}",
                span_type="custom",
                status=rng.choice(STATUSES),
                started_at=T0 + timedelta(milliseconds=start),
                ended_at=T0 + timedelta(milliseconds=start + rng.randint(0, 20) * 10),
            )
        )
    ids = [s.span_id for s in spans]
    links = tuple(
        RcaLink(rng.choice(ids), rng.choice(ids + ["ghost"]))
        for _ in range(rng.randint(0, count * 2))
    )
    flags = tuple(
        RcaFlag(f"f{i}", rng.choice([None, *ids]), "flagged")
        for i in range(rng.choice([0, 0, 1, 2]))
    )
    return RcaTrace("t", "s00", tuple(spans), links, (), flags)


def graph_of(trace: RcaTrace) -> DataFlowGraph:
    return build_data_flow_graph(
        trace.spans, trace.links, fallback_confidence=PARAMS.fallback_confidence
    )


def run(trace: RcaTrace) -> RcaResult:
    return analyze_trace(trace, version=RcaVersion.V0, parameters=PARAMS)


def bad_spans(trace: RcaTrace) -> set[str]:
    return {s for s, b in v0_badness(trace).items() if b}


params = pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"seed-{seed}")


@params
def test_no_failure_exactly_when_nothing_relevant_is_bad(seed: int) -> None:
    trace = random_trace(seed)
    graph = graph_of(trace)
    start = start_node(trace)
    relevant = graph.ancestors(start) | {start}

    result = run(trace)

    nothing_bad = not (bad_spans(trace) & relevant)
    assert (result.status is RcaStatus.NO_FAILURE) == nothing_bad
    if trace.flags:
        assert result.status is not RcaStatus.NO_FAILURE


@params
def test_root_cause_is_an_earliest_operational_error_or_flag(seed: int) -> None:
    # In v0 only errors, timeouts and flags carry information, and every other
    # span passes on what it got. So the root cause must be a bad ancestor of
    # the failed output with no bad ancestor of its own, and one exists
    # whenever the failed output has any bad ancestor.
    trace = random_trace(seed)
    graph = graph_of(trace)
    start = start_node(trace)
    bad = bad_spans(trace)
    earliest = {s for s in graph.ancestors(start) & bad if not graph.ancestors(s) & bad}

    result = run(trace)

    if earliest:
        assert result.root_cause_span_id in earliest
    else:
        assert result.root_cause_span_id is None


@params
def test_root_cause_has_an_operational_failure_or_a_flag(seed: int) -> None:
    trace = random_trace(seed)

    result = run(trace)

    if result.root_cause_span_id is not None:
        root = trace.span(result.root_cause_span_id)
        flagged = {f.span_id or trace.root_span_id for f in trace.flags}
        assert root.status in OPERATIONAL_FAILURES or root.span_id in flagged
        assert result.root_cause_component_key == root.component_key


@params
def test_roles_cover_every_span_with_one_root_cause_and_one_failed_output(
    seed: int,
) -> None:
    trace = random_trace(seed)

    result = run(trace)

    assert set(result.span_roles) == {s.span_id for s in trace.spans}
    roots = [s for s, r in result.span_roles.items() if r is SpanRole.ROOT_CAUSE]
    assert roots == ([] if result.root_cause_span_id is None else [roots[0]])
    if result.root_cause_span_id is not None:
        assert roots == [result.root_cause_span_id]
    outputs = [s for s, r in result.span_roles.items() if r is SpanRole.FAILED_OUTPUT]
    if result.status is RcaStatus.NO_FAILURE:
        assert outputs == []
    else:
        assert outputs == [start_node(trace)]
    assert SpanRole.DEGRADED not in result.span_roles.values()


@params
def test_path_is_ordered_and_runs_from_cause_to_output(seed: int) -> None:
    trace = random_trace(seed)
    graph = graph_of(trace)
    order = {s: i for i, s in enumerate(graph.topological_order())}

    result = run(trace)

    path = result.propagation_path
    if result.root_cause_span_id is None:
        assert path == ()
        return
    assert path[0] == result.root_cause_span_id
    assert path[-1] == start_node(trace)
    assert [order[s] for s in path] == sorted(order[s] for s in path)
    root_descendants = graph.descendants(path[0])
    for middle in path[1:-1]:
        assert middle in root_descendants
        assert result.span_roles[middle] in {SpanRole.PROPAGATED, SpanRole.UNKNOWN}


@params
def test_confidence_and_link_source_follow_the_path_strength(seed: int) -> None:
    trace = random_trace(seed)

    result = run(trace)

    if result.root_cause_span_id is None:
        assert result.confidence is None
        assert result.link_source is None
        return
    # v0 drops are 0 or 1, so confidence is the path strength itself.
    assert result.confidence in {LINK_CONFIDENCE, PARAMS.fallback_confidence}
    expected_source = (
        LinkSource.LINKS
        if result.confidence == LINK_CONFIDENCE
        else LinkSource.FALLBACK
    )
    assert result.link_source is expected_source
    assert result.status is RcaStatus.DIAGNOSED


@params
def test_candidates_are_ancestors_sorted_and_capped(seed: int) -> None:
    trace = random_trace(seed)
    ancestors = graph_of(trace).ancestors(start_node(trace))

    result = run(trace)

    ids = [c.span_id for c in result.candidate_causes]
    assert set(ids) <= ancestors
    assert len(ids) <= PARAMS.max_candidates
    scores = [c.score for c in result.candidate_causes]
    assert scores == sorted(scores, reverse=True)
    if result.root_cause_span_id is not None:
        assert result.root_cause_span_id in ids


@params
def test_result_does_not_depend_on_input_order(seed: int) -> None:
    trace = random_trace(seed)
    rng = random.Random(seed + 7)
    spans = list(trace.spans)
    links = list(trace.links)
    rng.shuffle(spans)
    rng.shuffle(links)
    shuffled = RcaTrace(
        trace.trace_id, trace.root_span_id, tuple(spans), tuple(links), (), trace.flags
    )

    assert run(shuffled) == run(trace)


def test_generator_reaches_every_status() -> None:
    """Guard against the generator quietly losing coverage after edits."""
    seen = {run(random_trace(seed)).status for seed in SEEDS}

    assert seen == set(RcaStatus)
