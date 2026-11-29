"""Unit tests for the RCA data-flow graph (KAN-44).

Each test builds a small trace by hand and checks one rule from steps 1 and 3
of docs/design/rca-algorithm.md.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import pytest

from app.forensics.graph import (
    DEFAULT_FALLBACK_CONFIDENCE,
    LINK_CONFIDENCE,
    DataFlowGraph,
    DataLink,
    Edge,
    EdgeSource,
    GraphWarningCode,
    SpanNode,
    build_data_flow_graph,
)

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def at(ms: int) -> datetime:
    return T0 + timedelta(milliseconds=ms)


def node(span_id: str, start: int, end: int, parent: str | None = "root") -> SpanNode:
    return SpanNode(span_id, parent, at(start), at(end))


def root(end: int = 1000) -> SpanNode:
    return node("root", 0, end, parent=None)


def link(
    producer: str, consumer: str, relation: str = "consumes_output_of"
) -> DataLink:
    return DataLink(producer, consumer, relation)


def pairs(graph: DataFlowGraph) -> set[tuple[str, str]]:
    return {(e.producer, e.consumer) for e in graph.edges}


def sources(graph: DataFlowGraph) -> dict[tuple[str, str], EdgeSource]:
    return {(e.producer, e.consumer): e.source for e in graph.edges}


def codes(graph: DataFlowGraph) -> list[GraphWarningCode]:
    return [w.code for w in graph.warnings]


# ---------------------------------------------------------------- recorded links


def test_links_become_full_confidence_edges() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200), node("c", 210, 300)]
    links = [link("a", "b"), link("b", "c"), link("c", "root")]

    graph = build_data_flow_graph(spans, links)

    assert pairs(graph) == {("a", "b"), ("b", "c"), ("c", "root")}
    assert all(e.confidence == LINK_CONFIDENCE for e in graph.edges)
    assert all(e.source is EdgeSource.LINK and not e.is_fallback for e in graph.edges)
    assert not graph.has_fallback_edges
    assert graph.warnings == ()


@pytest.mark.parametrize("relation", ["retries", "follows"])
def test_non_data_relations_are_ignored(relation: str) -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "b", relation)])

    # The link is not data flow, so b falls back to its previous sibling instead.
    assert graph.edge("a", "b") == Edge(
        "a", "b", DEFAULT_FALLBACK_CONFIDENCE, EdgeSource.SIBLING_ORDER
    )
    assert graph.warnings == ()


def test_relation_can_be_a_str_enum() -> None:
    class Relation(StrEnum):
        CONSUMES_OUTPUT_OF = "consumes_output_of"

    @dataclass(frozen=True)
    class EnumLink:
        from_span_id: str
        to_span_id: str
        relation: Relation

    spans = [root(), node("a", 10, 100), node("b", 10, 200)]
    graph = build_data_flow_graph(
        spans, [EnumLink("a", "b", Relation.CONSUMES_OUTPUT_OF)]
    )

    assert sources(graph)[("a", "b")] is EdgeSource.LINK


def test_duplicate_links_collapse_to_one_edge() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "b"), link("a", "b")])

    assert [(e.producer, e.consumer) for e in graph.incoming("b")] == [("a", "b")]


def test_self_link_is_skipped_with_one_warning_even_if_repeated() -> None:
    spans = [root(), node("a", 10, 100)]

    graph = build_data_flow_graph(spans, [link("a", "a")] * 3)

    assert graph.edge("a", "a") is None
    assert codes(graph) == [GraphWarningCode.SELF_LINK]
    assert graph.warnings[0].span_ids == ("a",)


@pytest.mark.parametrize(
    ("producer", "consumer", "unknown"),
    [("ghost", "a", "'ghost'"), ("a", "ghost", "'ghost'"), ("x", "y", "'x', 'y'")],
)
def test_dangling_link_is_skipped_with_warning(
    producer: str, consumer: str, unknown: str
) -> None:
    spans = [root(), node("a", 10, 100)]

    graph = build_data_flow_graph(spans, [link(producer, consumer)])

    assert "ghost" not in graph
    assert codes(graph) == [GraphWarningCode.DANGLING_LINK]
    assert unknown in graph.warnings[0].message
    assert graph.warnings[0].span_ids == (producer, consumer)


def test_link_into_a_span_suppresses_its_sibling_fallback() -> None:
    # c has a recorded producer (a), so F1 must not also guess b -> c.
    spans = [root(), node("a", 10, 100), node("b", 110, 200), node("c", 210, 300)]

    graph = build_data_flow_graph(spans, [link("a", "c")])

    assert graph.producers("c") == ("a",)
    assert sources(graph)[("a", "b")] is EdgeSource.SIBLING_ORDER


# ---------------------------------------------------------- fallback F1 (sibling)


def test_sibling_fallback_chains_sequential_children() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200), node("c", 210, 300)]

    graph = build_data_flow_graph(spans, [])

    assert sources(graph) == {
        ("a", "b"): EdgeSource.SIBLING_ORDER,
        ("b", "c"): EdgeSource.SIBLING_ORDER,
        ("c", "root"): EdgeSource.LAST_CHILD,
    }
    assert all(e.confidence == DEFAULT_FALLBACK_CONFIDENCE for e in graph.edges)
    assert graph.has_fallback_edges


def test_first_child_is_a_source() -> None:
    graph = build_data_flow_graph([root(), node("a", 10, 100)], [])

    assert graph.producers("a") == ()


def test_overlapping_siblings_get_no_fallback_edge() -> None:
    # a and b run in parallel, so neither consumed the other.
    spans = [root(), node("a", 10, 200), node("b", 50, 150)]

    graph = build_data_flow_graph(spans, [])

    assert graph.edge("a", "b") is None
    assert graph.edge("b", "a") is None


def test_sibling_fallback_picks_the_sibling_that_ended_last() -> None:
    # a ends at 100 and b at 150, both before c starts: c follows b.
    spans = [
        root(),
        node("a", 10, 100),
        node("b", 20, 150),
        node("c", 200, 300),
    ]

    graph = build_data_flow_graph(spans, [])

    assert graph.producers("c") == ("b",)


def test_sibling_ending_exactly_when_the_next_starts_counts_as_before() -> None:
    spans = [root(), node("a", 10, 100), node("b", 100, 200)]

    graph = build_data_flow_graph(spans, [])

    assert graph.producers("b") == ("a",)


def test_sibling_fallback_ties_break_by_start_time_then_span_id() -> None:
    later_start = [
        root(),
        node("a", 10, 100),
        node("b", 50, 100),
        node("c", 200, 300),
    ]
    assert build_data_flow_graph(later_start, []).producers("c") == ("b",)

    same_times = [
        root(),
        node("m", 10, 100),
        node("n", 10, 100),
        node("c", 200, 300),
    ]
    assert build_data_flow_graph(same_times, []).producers("c") == ("n",)


def test_sibling_fallback_never_crosses_parents() -> None:
    spans = [
        root(),
        node("p1", 10, 400),
        node("p2", 500, 900),
        node("a", 20, 100, parent="p1"),
        node("b", 510, 600, parent="p2"),
    ]

    graph = build_data_flow_graph(spans, [])

    # b is p2's first child, so it is a source even though a ended earlier.
    assert graph.producers("b") == ()
    # p2 gets its input from p1 (F1) and its output from its last child b (F2).
    assert sources(graph)[("p1", "p2")] is EdgeSource.SIBLING_ORDER
    assert sources(graph)[("b", "p2")] is EdgeSource.LAST_CHILD


def test_top_level_spans_are_treated_as_siblings() -> None:
    spans = [node("x", 0, 100, parent=None), node("y", 200, 300, parent=None)]

    graph = build_data_flow_graph(spans, [])

    assert sources(graph) == {("x", "y"): EdgeSource.SIBLING_ORDER}


# ------------------------------------------------------------ fallback F2 (child)


def test_parent_gets_an_edge_from_its_last_child() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "b")])

    assert graph.edge("b", "root") == Edge(
        "b", "root", DEFAULT_FALLBACK_CONFIDENCE, EdgeSource.LAST_CHILD
    )


def test_parent_with_a_child_link_gets_no_last_child_edge() -> None:
    # The SDK recorded that root consumed a. F2 must not add b -> root as well.
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "root")])

    assert graph.producers("root") == ("a",)


def test_last_child_means_latest_end_not_latest_start() -> None:
    spans = [root(), node("long", 10, 900), node("short", 100, 200)]

    graph = build_data_flow_graph(spans, [])

    assert graph.producers("root") == ("long",)


def test_last_child_fallback_applies_at_every_level() -> None:
    spans = [
        root(),
        node("step", 10, 500),
        node("inner1", 20, 100, parent="step"),
        node("inner2", 110, 400, parent="step"),
    ]

    graph = build_data_flow_graph(spans, [])

    assert sources(graph) == {
        ("inner1", "inner2"): EdgeSource.SIBLING_ORDER,
        ("inner2", "step"): EdgeSource.LAST_CHILD,
        ("step", "root"): EdgeSource.LAST_CHILD,
    }
    assert graph.ancestors("root") == {"step", "inner1", "inner2"}


def test_custom_fallback_confidence_is_used_for_both_fallbacks() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [], fallback_confidence=0.25)

    assert {e.confidence for e in graph.edges} == {0.25}


@pytest.mark.parametrize("bad", [0.0, 1.0, 1.5, -0.1, float("nan"), float("inf")])
def test_fallback_confidence_must_be_between_0_and_1(bad: float) -> None:
    with pytest.raises(ValueError, match="fallback_confidence"):
        build_data_flow_graph([root()], [], fallback_confidence=bad)


# ----------------------------------------------------------- structure (step 1)


def test_missing_parent_is_warned_and_treated_as_top_level() -> None:
    spans = [root(), node("orphan", 1200, 1300, parent="gone")]

    graph = build_data_flow_graph(spans, [])

    assert codes(graph) == [GraphWarningCode.MISSING_PARENT]
    assert graph.warnings[0].span_ids == ("orphan",)
    assert "'gone'" in graph.warnings[0].message
    # As a top-level span it follows root by sibling order.
    assert sources(graph) == {("root", "orphan"): EdgeSource.SIBLING_ORDER}


def test_duplicate_span_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate span_id 'a'"):
        build_data_flow_graph([root(), node("a", 10, 20), node("a", 30, 40)], [])


def test_span_ending_before_it_starts_is_rejected() -> None:
    with pytest.raises(ValueError, match="'a' ends before it starts"):
        build_data_flow_graph([root(), node("a", 50, 40)], [])


def test_empty_trace_gives_an_empty_graph() -> None:
    graph = build_data_flow_graph([], [])

    assert len(graph) == 0
    assert graph.edges == ()
    assert graph.topological_order() == ()


# -------------------------------------------------------------------- cycles


def test_two_link_cycle_drops_the_edge_into_the_earlier_span() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "b"), link("b", "a")])

    # Both edges have confidence 1.0, so the tie goes to the edge into a,
    # the span that started first.
    assert graph.dropped_edges == (Edge("b", "a", LINK_CONFIDENCE, EdgeSource.LINK),)
    assert graph.edge("a", "b") is not None
    assert codes(graph) == [GraphWarningCode.CYCLE_BROKEN]
    assert set(graph.warnings[0].span_ids) == {"a", "b"}
    assert "'b' -> 'a'" in graph.warnings[0].message


def test_cycle_breaking_prefers_dropping_a_fallback_edge() -> None:
    # A link says child consumed root's output; F2 then adds child -> root.
    # The inferred edge is weaker, so it is the one dropped.
    spans = [root(), node("child", 10, 100)]

    graph = build_data_flow_graph(spans, [link("root", "child")])

    assert graph.edge("root", "child") is not None
    assert graph.dropped_edges == (
        Edge("child", "root", DEFAULT_FALLBACK_CONFIDENCE, EdgeSource.LAST_CHILD),
    )


def test_three_span_cycle_is_broken_once() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200), node("c", 210, 300)]
    links = [link("a", "b"), link("b", "c"), link("c", "a"), link("c", "root")]

    graph = build_data_flow_graph(spans, links)

    assert graph.dropped_edges == (Edge("c", "a", LINK_CONFIDENCE, EdgeSource.LINK),)
    assert pairs(graph) == {("a", "b"), ("b", "c"), ("c", "root")}


def test_independent_cycles_are_all_broken() -> None:
    spans = [
        root(),
        node("a", 10, 100),
        node("b", 110, 200),
        node("c", 210, 300),
        node("d", 310, 400),
    ]
    links = [link("a", "b"), link("b", "a"), link("c", "d"), link("d", "c")]

    graph = build_data_flow_graph(spans, links)

    assert len(graph.dropped_edges) == 2
    assert codes(graph) == [GraphWarningCode.CYCLE_BROKEN] * 2
    assert len(graph.topological_order()) == len(spans)


def test_acyclic_input_drops_nothing() -> None:
    spans = [root(), node("a", 10, 100), node("b", 110, 200)]

    graph = build_data_flow_graph(spans, [link("a", "b"), link("b", "root")])

    assert graph.dropped_edges == ()
    assert GraphWarningCode.CYCLE_BROKEN not in codes(graph)


# ------------------------------------------------------------------- queries


@pytest.fixture
def diamond() -> DataFlowGraph:
    #        a
    #      /   \
    #     b     c
    #      \   /
    #        d  -> root
    spans = [
        root(),
        node("a", 10, 100),
        node("b", 110, 200),
        node("c", 120, 210),
        node("d", 300, 400),
    ]
    links = [
        link("a", "b"),
        link("a", "c"),
        link("b", "d"),
        link("c", "d"),
        link("d", "root"),
    ]
    return build_data_flow_graph(spans, links)


def test_producers_consumers_and_edges(diamond: DataFlowGraph) -> None:
    assert diamond.producers("d") == ("b", "c")
    assert diamond.consumers("a") == ("b", "c")
    assert [e.producer for e in diamond.incoming("d")] == ["b", "c"]
    assert [e.consumer for e in diamond.outgoing("a")] == ["b", "c"]
    assert diamond.edge("a", "d") is None


def test_ancestors_and_descendants(diamond: DataFlowGraph) -> None:
    assert diamond.ancestors("root") == {"a", "b", "c", "d"}
    assert diamond.ancestors("d") == {"a", "b", "c"}
    assert diamond.ancestors("a") == frozenset()
    assert diamond.descendants("a") == {"b", "c", "d", "root"}
    assert diamond.descendants("root") == frozenset()


def test_topological_order_puts_producers_first_and_breaks_ties_by_start(
    diamond: DataFlowGraph,
) -> None:
    order = diamond.topological_order()

    assert order == ("a", "b", "c", "d", "root")
    position = {span_id: i for i, span_id in enumerate(order)}
    assert all(position[e.producer] < position[e.consumer] for e in diamond.edges)


def test_span_ids_are_in_span_order(diamond: DataFlowGraph) -> None:
    assert diamond.span_ids == ("root", "a", "b", "c", "d")


def test_container_protocol(diamond: DataFlowGraph) -> None:
    assert len(diamond) == 5
    assert "a" in diamond
    assert "z" not in diamond


@pytest.mark.parametrize(
    "query",
    ["incoming", "outgoing", "producers", "consumers", "ancestors", "descendants"],
)
def test_queries_reject_unknown_spans(diamond: DataFlowGraph, query: str) -> None:
    with pytest.raises(KeyError):
        getattr(diamond, query)("z")


def test_edge_lookup_rejects_unknown_spans(diamond: DataFlowGraph) -> None:
    with pytest.raises(KeyError):
        diamond.edge("a", "z")


# ------------------------------------------------------------------- inputs


def test_accepts_any_objects_with_the_right_attributes() -> None:
    @dataclass(frozen=True)
    class RichSpan:
        span_id: str
        parent_span_id: str | None
        started_at: datetime
        ended_at: datetime
        component_key: str

    spans = [
        RichSpan("root", None, at(0), at(500), "rag.pipeline"),
        RichSpan("gen", "root", at(10), at(400), "rag.generator"),
    ]

    graph = build_data_flow_graph(spans, [])

    assert graph.producers("root") == ("gen",)


def test_input_iterables_are_consumed_once() -> None:
    spans = iter([root(), node("a", 10, 100), node("b", 110, 200)])
    links = iter([link("a", "b")])

    graph = build_data_flow_graph(spans, links)

    assert pairs(graph) == {("a", "b"), ("b", "root")}
