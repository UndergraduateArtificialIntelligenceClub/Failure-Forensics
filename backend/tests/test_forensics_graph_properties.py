"""Randomized property tests for the RCA data-flow graph (KAN-44).

Each seed generates a messy trace: nested spans, parallel and sequential
siblings, missing parents, and links that are duplicated, self-referencing,
dangling, non-data or cyclic. The properties below must hold for every one.

Seeds are fixed, so a failure always reproduces. To investigate one, run
``pytest tests/test_forensics_graph_properties.py -k "seed-123"``.
"""

import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.forensics.graph import (
    DATA_FLOW_RELATION,
    LINK_CONFIDENCE,
    DataFlowGraph,
    DataLink,
    EdgeSource,
    GraphWarningCode,
    SpanNode,
    build_data_flow_graph,
)

SEEDS = range(400)
T0 = datetime(2026, 11, 28, tzinfo=UTC)
RELATIONS = [DATA_FLOW_RELATION] * 6 + ["retries", "follows"]


@dataclass(frozen=True)
class RandomTrace:
    spans: list[SpanNode]
    links: list[DataLink]
    fallback: float


def random_trace(seed: int) -> RandomTrace:
    rng = random.Random(seed)
    count = rng.randint(1, 24)
    spans: list[SpanNode] = []
    for index in range(count):
        span_id = f"s{index:02d}"
        if index == 0:
            parent = None
        elif rng.random() < 0.05:
            parent = "missing-parent"
        elif rng.random() < 0.1:
            parent = None
        else:
            parent = spans[rng.randrange(index)].span_id
        start = rng.randint(0, 50) * 10  # coarse grid, so ties happen
        length = rng.randint(0, 30) * 10
        spans.append(
            SpanNode(
                span_id,
                parent,
                T0 + timedelta(milliseconds=start),
                T0 + timedelta(milliseconds=start + length),
            )
        )

    ids = [s.span_id for s in spans]
    links: list[DataLink] = []
    for _ in range(rng.randint(0, count * 2)):
        roll = rng.random()
        if roll < 0.05:
            producer = consumer = rng.choice(ids)
        elif roll < 0.1:
            producer, consumer = rng.choice(ids), "ghost"
        else:
            producer, consumer = rng.choice(ids), rng.choice(ids)
        links.append(DataLink(producer, consumer, rng.choice(RELATIONS)))
    if links and rng.random() < 0.3:
        links.append(links[0])  # duplicate

    return RandomTrace(spans, links, rng.choice([0.1, 0.5, 0.9]))


def build(trace: RandomTrace) -> DataFlowGraph:
    return build_data_flow_graph(
        trace.spans, trace.links, fallback_confidence=trace.fallback
    )


def valid_data_links(trace: RandomTrace) -> set[tuple[str, str]]:
    ids = {s.span_id for s in trace.spans}
    return {
        (link.from_span_id, link.to_span_id)
        for link in trace.links
        if link.relation == DATA_FLOW_RELATION
        and link.from_span_id != link.to_span_id
        and link.from_span_id in ids
        and link.to_span_id in ids
    }


def effective_parent(trace: RandomTrace) -> dict[str, str | None]:
    ids = {s.span_id for s in trace.spans}
    return {
        s.span_id: s.parent_span_id if s.parent_span_id in ids else None
        for s in trace.spans
    }


params = pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"seed-{seed}")


@params
def test_graph_is_acyclic_and_order_respects_every_edge(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)

    order = graph.topological_order()
    assert sorted(order) == sorted(s.span_id for s in trace.spans)
    position = {span_id: i for i, span_id in enumerate(order)}
    assert all(position[e.producer] < position[e.consumer] for e in graph.edges)


@params
def test_confidence_matches_edge_source(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)

    for edge in graph.edges + graph.dropped_edges:
        if edge.source is EdgeSource.LINK:
            assert edge.confidence == LINK_CONFIDENCE
        else:
            assert edge.confidence == trace.fallback


@params
def test_every_valid_data_link_is_kept_or_dropped_for_a_cycle(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)

    link_edges = {
        (e.producer, e.consumer)
        for e in graph.edges + graph.dropped_edges
        if e.source is EdgeSource.LINK
    }
    assert link_edges == valid_data_links(trace)


@params
def test_sibling_fallback_edges_follow_rule_f1(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)
    by_id = {s.span_id: s for s in trace.spans}
    parent = effective_parent(trace)
    linked = {consumer for _, consumer in valid_data_links(trace)}

    f1 = [
        e
        for e in graph.edges + graph.dropped_edges
        if e.source is EdgeSource.SIBLING_ORDER
    ]
    for edge in f1:
        producer, consumer = by_id[edge.producer], by_id[edge.consumer]
        assert parent[edge.producer] == parent[edge.consumer]
        assert producer.ended_at <= consumer.started_at
        assert edge.consumer not in linked
    # At most one F1 producer per span.
    assert len({e.consumer for e in f1}) == len(f1)

    # Every unlinked span with an earlier-finishing sibling got exactly one.
    f1_consumers = {e.consumer for e in f1}
    for span in trace.spans:
        if span.span_id in linked:
            continue
        has_earlier = any(
            other.span_id != span.span_id
            and parent[other.span_id] == parent[span.span_id]
            and other.ended_at <= span.started_at
            for other in trace.spans
        )
        assert (span.span_id in f1_consumers) == has_earlier


@params
def test_last_child_edges_follow_rule_f2(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)
    parent = effective_parent(trace)
    data_links = valid_data_links(trace)

    f2 = [
        e
        for e in graph.edges + graph.dropped_edges
        if e.source is EdgeSource.LAST_CHILD
    ]
    for edge in f2:
        assert parent[edge.producer] == edge.consumer
        assert not any(
            (child, edge.consumer) in data_links
            for child, p in parent.items()
            if p == edge.consumer
        )
    assert len({e.consumer for e in f2}) == len(f2)

    parents_with_children = {p for p in parent.values() if p is not None}
    for parent_id in parents_with_children:
        has_child_link = any(
            (child, parent_id) in data_links
            for child, p in parent.items()
            if p == parent_id
        )
        got_f2 = any(e.consumer == parent_id for e in f2)
        assert got_f2 == (not has_child_link)


@params
def test_ancestors_and_descendants_are_consistent(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)

    for span_id in graph.span_ids:
        ancestors = graph.ancestors(span_id)
        expected: set[str] = set()
        for producer in graph.producers(span_id):
            expected |= {producer} | graph.ancestors(producer)
        assert ancestors == expected
        assert span_id not in ancestors
        for other in graph.span_ids:
            assert (other in ancestors) == (span_id in graph.descendants(other))


@params
def test_each_broken_cycle_is_reported_once(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)

    cycle_warnings = [
        w for w in graph.warnings if w.code is GraphWarningCode.CYCLE_BROKEN
    ]
    assert len(cycle_warnings) == len(graph.dropped_edges)
    for warning, edge in zip(cycle_warnings, graph.dropped_edges, strict=True):
        assert edge.producer in warning.span_ids
        assert edge.consumer in warning.span_ids


@params
def test_link_warnings_match_the_bad_links(seed: int) -> None:
    trace = random_trace(seed)
    graph = build(trace)
    ids = {s.span_id for s in trace.spans}
    data = {
        (link.from_span_id, link.to_span_id)
        for link in trace.links
        if link.relation == DATA_FLOW_RELATION
    }

    self_links = sum(1 for p, c in data if p == c)
    dangling = sum(1 for p, c in data if p != c and (p not in ids or c not in ids))
    missing_parents = sum(
        1 for s in trace.spans if s.parent_span_id and s.parent_span_id not in ids
    )
    by_code = [w.code for w in graph.warnings]
    assert by_code.count(GraphWarningCode.SELF_LINK) == self_links
    assert by_code.count(GraphWarningCode.DANGLING_LINK) == dangling
    assert by_code.count(GraphWarningCode.MISSING_PARENT) == missing_parents


@params
def test_result_does_not_depend_on_input_order(seed: int) -> None:
    trace = random_trace(seed)
    shuffled_spans = list(trace.spans)
    shuffled_links = list(trace.links)
    rng = random.Random(seed + 10_000)
    rng.shuffle(shuffled_spans)
    rng.shuffle(shuffled_links)

    first = build(trace)
    second = build_data_flow_graph(
        shuffled_spans, shuffled_links, fallback_confidence=trace.fallback
    )

    assert first.edges == second.edges
    assert first.dropped_edges == second.dropped_edges
    assert first.warnings == second.warnings
    assert first.topological_order() == second.topological_order()


def test_generator_exercises_every_branch() -> None:
    """Guard against the generator quietly losing coverage after edits."""
    seen_sources: set[EdgeSource] = set()
    seen_warnings: set[GraphWarningCode] = set()
    for seed in SEEDS:
        graph = build(random_trace(seed))
        seen_sources |= {e.source for e in graph.edges + graph.dropped_edges}
        seen_warnings |= {w.code for w in graph.warnings}

    assert seen_sources == set(EdgeSource)
    assert seen_warnings == set(GraphWarningCode)
